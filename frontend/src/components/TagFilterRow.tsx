import {
  type CSSProperties,
  type MouseEvent,
  type PointerEvent as ReactPointerEvent,
  useRef,
  useState,
} from "react";
import { api, type Tag } from "../api";
import { useConfirm } from "./ConfirmDialog";
import { useToast } from "./Toast";
import { useI18n } from "../i18n";
import { IconButton } from "./ui/Button";
import Icon from "./ui/Icon";
import Sheet from "./ui/Sheet";
import {
  openContextMenuFromEvent,
  openContextMenuFromKeyboard,
  useContextMenu,
} from "./ui/ContextMenu";

const LONG_PRESS_MS = 500;
const LONG_PRESS_SLOP = 8;

const COLLAPSED_KEY = "imagen-tags-collapsed";

function readCollapsed(): boolean {
  try {
    return localStorage.getItem(COLLAPSED_KEY) === "1";
  } catch {
    return false;
  }
}

// Tag filter chips shared by Library and History. Collapsing keeps one line:
// the active chip plus how many tags are hidden. The choice is per browser.
// On the phone the chips stay on one scrolling line and the full list lives in
// a bottom sheet — only the tags collapse, never the source/star filters.
export default function TagFilterRow({
  tags,
  value,
  onChange,
  phone = false,
  total,
  onTagsChanged,
}: {
  tags: Tag[];
  value: number | null;
  onChange: (id: number | null) => void;
  phone?: boolean;
  // Library total, for the sheet footer when no tag is selected.
  total?: number;
  // Called after a tag is deleted so the page can reload tags and results.
  onTagsChanged?: () => void;
}) {
  const { t } = useI18n();
  const askConfirm = useConfirm();
  const toast = useToast();
  const { open: openMenu } = useContextMenu();
  const [renamingId, setRenamingId] = useState<number | null>(null);
  const [draft, setDraft] = useState("");
  const press = useRef<{ timer: number; x: number; y: number } | null>(null);
  const suppressClick = useRef(false);
  const [collapsed, setCollapsed] = useState(readCollapsed);
  const [sheetOpen, setSheetOpen] = useState(false);
  const [search, setSearch] = useState("");

  const toggle = () => {
    const next = !collapsed;
    setCollapsed(next);
    try {
      localStorage.setItem(COLLAPSED_KEY, next ? "1" : "0");
    } catch {
      // Storage may be unavailable; the toggle still works for this session.
    }
  };

  // Blank space anywhere in the row toggles the list too; chips and the
  // chevron keep their own clicks. The chevron stays the keyboard control.
  const toggleFromRow = (e: MouseEvent<HTMLDivElement>) => {
    if (tags.length === 0) return;
    if (!(e.target instanceof Element)) return;
    if (e.target.closest("button, a, input, select, textarea")) return;
    toggle();
  };

  const removeTag = async (tag: Tag) => {
    const ok = await askConfirm({
      message: t("confirm_delete_tag", { name: tag.name, n: tag.count }),
      confirmLabel: t("delete"),
      danger: true,
    });
    if (!ok) return;
    try {
      await api.deleteTag(tag.id);
      if (value === tag.id) onChange(null);
      onTagsChanged?.();
    } catch (e) {
      toast(t("op_failed", { msg: (e as Error).message }));
    }
  };

  const commitRename = async (tag: Tag) => {
    const name = draft.trim();
    setRenamingId(null);
    if (!name || name === tag.name) return;
    try {
      await api.updateTag(tag.id, { name });
      onTagsChanged?.();
    } catch (e) {
      const err = e as Error & { status?: number };
      toast(err.status === 409 ? t("tag_name_taken", { name }) : t("op_failed", { msg: err.message }));
    }
  };

  const createTag = async (name: string) => {
    try {
      await api.createTag(name);
      onTagsChanged?.();
    } catch (e) {
      const err = e as Error & { status?: number };
      toast(err.status === 409 ? t("tag_name_taken", { name }) : t("op_failed", { msg: err.message }));
    }
  };

  const openTagMenu = (tag: Tag, trigger: HTMLElement, x: number, y: number) => {
    openMenu({
      x,
      y,
      trigger,
      images: [],
      title: tag.name,
      ariaLabel: t("tag_menu"),
      sections: [
        [
          {
            id: "rename",
            label: t("rename_tag"),
            icon: "edit",
            onSelect: () => {
              setDraft(tag.name);
              setRenamingId(tag.id);
            },
          },
          {
            id: "delete",
            label: t("delete_tag"),
            icon: "delete",
            danger: true,
            onSelect: () => removeTag(tag),
          },
        ],
      ],
      // Same new-tag row as the image menu's Tags submenu, for creating a tag
      // without first opening an image.
      create: {
        label: t("new_tag_placeholder"),
        placeholder: t("new_tag_placeholder"),
        onCreate: (name) => createTag(name),
      },
    });
  };

  const cancelPress = () => {
    if (press.current) window.clearTimeout(press.current.timer);
    press.current = null;
  };

  const chip = (tag: Tag, onClick?: () => void) => {
    if (renamingId === tag.id) {
      return (
        <span key={tag.id} className="tag-chip tag-chip-edit">
          <input
            autoFocus
            value={draft}
            maxLength={64}
            aria-label={t("rename_tag")}
            style={{ width: `${Math.max(draft.length, 4) + 1}ch` }}
            onChange={(e) => setDraft(e.target.value)}
            onFocus={(e) => e.currentTarget.select()}
            onBlur={() => void commitRename(tag)}
            onKeyDown={(e) => {
              if (e.key === "Enter") e.currentTarget.blur();
              else if (e.key === "Escape") {
                setDraft(tag.name);
                setRenamingId(null);
              }
            }}
          />
        </span>
      );
    }
    return (
      <button
        key={tag.id}
        className={`tag-chip${value === tag.id ? " on" : ""}`}
        style={tag.color ? ({ "--tag-color": tag.color } as CSSProperties) : undefined}
        aria-pressed={value === tag.id}
        aria-haspopup="menu"
        onClick={() => {
          if (suppressClick.current) {
            suppressClick.current = false;
            return;
          }
          (onClick ?? (() => onChange(value === tag.id ? null : tag.id)))();
        }}
        onContextMenu={(e) =>
          openContextMenuFromEvent(e, (trigger, x, y) => openTagMenu(tag, trigger, x, y))
        }
        onKeyDown={(e) => {
          openContextMenuFromKeyboard(e, (trigger, x, y) => openTagMenu(tag, trigger, x, y));
        }}
        onPointerDown={(e: ReactPointerEvent<HTMLButtonElement>) => {
          suppressClick.current = false;
          if (e.pointerType === "mouse") return;
          cancelPress();
          const trigger = e.currentTarget;
          const { clientX: x, clientY: y } = e;
          press.current = {
            x,
            y,
            timer: window.setTimeout(() => {
              press.current = null;
              suppressClick.current = true;
              openTagMenu(tag, trigger, x, y);
            }, LONG_PRESS_MS),
          };
        }}
        onPointerMove={(e) => {
          const p = press.current;
          if (p && Math.hypot(e.clientX - p.x, e.clientY - p.y) > LONG_PRESS_SLOP) cancelPress();
        }}
        onPointerUp={cancelPress}
        onPointerCancel={cancelPress}
        onPointerLeave={cancelPress}
      >
        {tag.name}
        <span className="tag-count">{tag.count}</span>
      </button>
    );
  };

  const active = tags.find((tag) => tag.id === value);
  const allChip = (
    <button
      className={`tag-chip${value === null ? " on" : ""}`}
      aria-pressed={value === null}
      onClick={() => onChange(null)}
    >
      {t("tags_all")}
    </button>
  );

  if (phone) {
    if (tags.length === 0) return null;
    const filtered = search.trim()
      ? tags.filter((tag) => tag.name.toLowerCase().includes(search.trim().toLowerCase()))
      : tags;
    const resultCount = active?.count ?? total;
    return (
      <>
        <div className="phone-tagrow">
          <div className="phone-tagscroll">
            {allChip}
            {tags.map((tag) => chip(tag))}
          </div>
          <button
            type="button"
            className="phone-tagmore"
            aria-haspopup="dialog"
            onClick={() => {
              setSearch("");
              setSheetOpen(true);
            }}
          >
            {t("tags_label")}
            {value !== null && <span className="phone-tagmore-count">1</span>}
            <Icon name="chevronDown" size="sm" />
          </button>
        </div>

        {sheetOpen && (
          <Sheet
            title={t("phone_tags_title")}
            onClose={() => setSheetOpen(false)}
            footer={
              <>
                <button
                  type="button"
                  className="btn"
                  style={{ flex: 1 }}
                  onClick={() => onChange(null)}
                >
                  {t("phone_clear")}
                </button>
                <button
                  type="button"
                  className="btn primary"
                  style={{ flex: 2 }}
                  onClick={() => setSheetOpen(false)}
                >
                  {resultCount !== undefined
                    ? t("phone_show_n", { n: resultCount })
                    : t("done")}
                </button>
              </>
            }
          >
            <label className="sheet-tags-search">
              <Icon name="search" size="sm" />
              <input
                value={search}
                placeholder={t("phone_find_tag")}
                aria-label={t("phone_find_tag")}
                onChange={(e) => setSearch(e.target.value)}
              />
            </label>
            <div className="sheet-tag-wrap">
              {filtered.length === 0 && <span className="muted small">{t("no_tags")}</span>}
              {filtered.map((tag) =>
                chip(tag, () => {
                  onChange(value === tag.id ? null : tag.id);
                }),
              )}
            </div>
          </Sheet>
        )}
      </>
    );
  }

  return (
    <div
      className={`tag-filter-row${collapsed ? " collapsed" : ""}${
        tags.length > 0 ? " toggleable" : ""
      }`}
      onClick={toggleFromRow}
    >
      <div className="tag-filter-chips">
        {collapsed ? (
          <>
            {active ? chip(active) : allChip}
            <span className="tag-hidden-count">
              {t("tags_hidden_n", { n: tags.length - (active ? 1 : 0) })}
            </span>
          </>
        ) : (
          <>
            {allChip}
            {tags.map((tag) => chip(tag))}
          </>
        )}
      </div>
      {tags.length > 0 && (
        <IconButton
          className="tag-filter-toggle"
          icon={collapsed ? "chevronDown" : "chevronUp"}
          label={collapsed ? t("tags_show") : t("tags_hide")}
          aria-expanded={!collapsed}
          onClick={toggle}
        />
      )}
    </div>
  );
}
