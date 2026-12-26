import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  PixelIconName,
  type SkillSummary,
} from "../types";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";
import { SkillPackageInstallerCard } from "./SkillPackageInstallerCard";

export interface ExtensionsTabProps {
  bridge: SeraphHostBridge;
  focusTarget?: string | null;
  onOpenArmory?: () => void;
}

interface CatalogItemRow {
  id?: string;
  catalog_id?: string;
  extension_id?: string;
  name: string;
  type: string;
  description?: string;
  category?: string;
  installed?: boolean;
  bundled?: boolean;
}

enum FocusTargetKind {
  Pack = "pack",
  Skill = "skill",
}

interface ParsedFocusTarget {
  kind: FocusTargetKind | null;
  value: string;
}

function parseFocusTarget(focusTarget?: string | null): ParsedFocusTarget | null {
  if (!focusTarget) return null;
  const trimmed = focusTarget.trim();
  if (!trimmed) return null;
  const lower = trimmed.toLowerCase();
  if (lower.startsWith("pack:")) {
    const val = trimmed.slice(5).trim().toLowerCase();
    return val ? { kind: FocusTargetKind.Pack, value: val } : null;
  }
  if (lower.startsWith("skill:")) {
    const val = trimmed.slice(6).trim().toLowerCase();
    return val ? { kind: FocusTargetKind.Skill, value: val } : null;
  }
  return { kind: null, value: lower };
}

function matchesSkillFocus(skill: SkillSummary, parsed: ParsedFocusTarget | null): boolean {
  if (!parsed || parsed.kind === FocusTargetKind.Pack) return false;
  if (typeof skill.name !== "string") return false;
  return skill.name.trim().toLowerCase() === parsed.value;
}

function matchesCatalogFocus(
  item: CatalogItemRow,
  parsed: ParsedFocusTarget | null,
  matchedInSkills: boolean,
): boolean {
  if (!parsed) return false;
  const itemType = typeof item.type === "string" ? item.type.trim().toLowerCase() : "";
  if (parsed.kind === FocusTargetKind.Pack) {
    if (itemType !== "extension_pack") return false;
  } else if (parsed.kind === FocusTargetKind.Skill) {
    if (matchedInSkills || itemType !== "skill") return false;
  } else if (matchedInSkills) {
    return false;
  }
  const candidates = [item.catalog_id, item.extension_id, item.id, item.name]
    .filter((v): v is string => typeof v === "string" && v.trim().length > 0)
    .map((v) => v.trim().toLowerCase());
  return candidates.includes(parsed.value);
}

export function ExtensionsTab({ bridge, focusTarget, onOpenArmory }: ExtensionsTabProps) {
  const [skills, setSkills] = useState<SkillSummary[]>([]);
  const [catalogItems, setCatalogItems] = useState<CatalogItemRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const focusedItemRef = useRef<HTMLLIElement | null>(null);
  const lastScrolledTargetRef = useRef<string | null>(null);
  const parsedFocus = useMemo(() => parseFocusTarget(focusTarget), [focusTarget]);
  const matchedInSkills = useMemo(
    () => skills.some((skill) => matchesSkillFocus(skill, parsedFocus)),
    [skills, parsedFocus],
  );

  const loadAll = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [skillsRes, catRes] = await Promise.allSettled([
        bridge.apiFetch("/api/skills", { cache: "no-store" }),
        bridge.apiFetch("/api/catalog", { cache: "no-store" }),
      ]);
      const errors: string[] = [];
      if (skillsRes.status === "fulfilled") {
        if (skillsRes.value.ok) {
          const data = (await skillsRes.value.json()) as { skills?: SkillSummary[] } | SkillSummary[];
          const list = Array.isArray(data) ? data : Array.isArray(data.skills) ? data.skills : [];
          setSkills(list);
        } else {
          errors.push(`Skills unavailable (HTTP ${skillsRes.value.status})`);
        }
      } else {
        errors.push(`Failed to load skills: ${String(skillsRes.reason)}`);
      }
      if (catRes.status === "fulfilled") {
        if (catRes.value.ok) {
          const data = (await catRes.value.json()) as { items?: CatalogItemRow[] };
          setCatalogItems(Array.isArray(data.items) ? data.items : []);
        } else {
          errors.push(`Catalog unavailable (HTTP ${catRes.value.status})`);
        }
      } else {
        errors.push(`Failed to load catalog: ${String(catRes.reason)}`);
      }
      if (errors.length > 0) {
        setError(errors.join(" · "));
      }
    } catch (err) {
      setError(`Failed to load extensions: ${String(err)}`);
    } finally {
      setLoading(false);
    }
  }, [bridge]);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  useEffect(() => {
    if (!parsedFocus) {
      lastScrolledTargetRef.current = null;
      return;
    }
    const targetKey = `${parsedFocus.kind ?? "any"}:${parsedFocus.value}`;
    if (loading || lastScrolledTargetRef.current === targetKey) return;
    const el = focusedItemRef.current;
    if (!el) return;

    const scrollToTarget = () => {
      lastScrolledTargetRef.current = targetKey;
      if (typeof el.scrollIntoView === "function") {
        el.scrollIntoView({ behavior: "auto", block: "center" });
      }
      const drawerBody = el.closest(".px-drawer-body");
      if (
        drawerBody instanceof HTMLElement
        && drawerBody.scrollHeight > drawerBody.clientHeight
      ) {
        const bodyRect = drawerBody.getBoundingClientRect();
        const elRect = el.getBoundingClientRect();
        const isVisible = elRect.top >= bodyRect.top && elRect.bottom <= bodyRect.bottom;
        if (!isVisible) {
          drawerBody.scrollTop = Math.max(
            0,
            drawerBody.scrollTop + (elRect.top - bodyRect.top) - (drawerBody.clientHeight - elRect.height) / 2,
          );
        }
      }
    };

    if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
      const frameId = window.requestAnimationFrame(scrollToTarget);
      return () => window.cancelAnimationFrame(frameId);
    }
    scrollToTarget();
    return undefined;
  }, [loading, parsedFocus, skills, catalogItems]);

  const handleToggleSkill = async (skill: SkillSummary) => {
    setBusyKey(`skill:${skill.name}`);
    setError(null);
    setNotice(null);
    try {
      const resp = await bridge.apiFetch(`/api/skills/${encodeURIComponent(skill.name)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !skill.enabled }),
      });
      if (!resp.ok) {
        setError(`Failed to update skill '${skill.name}' (HTTP ${resp.status}).`);
        return;
      }
      setNotice(`${skill.enabled ? "Disabled" : "Enabled"} skill "${skill.name}".`);
      await loadAll();
    } catch (err) {
      setError(`Failed to update skill: ${String(err)}`);
    } finally {
      setBusyKey(null);
    }
  };

  const handleInstallCatalogItem = async (item: CatalogItemRow) => {
    setBusyKey(`install:${item.name}`);
    setError(null);
    setNotice(null);
    try {
      const resp = await bridge.apiFetch(`/api/catalog/install/${encodeURIComponent(item.name)}`, {
        method: "POST",
      });
      if (!resp.ok) {
        setError(`Failed to install '${item.name}' (HTTP ${resp.status}).`);
        return;
      }
      setNotice(`Installed "${item.name}".`);
      await loadAll();
    } catch (err) {
      setError(`Failed to install item: ${String(err)}`);
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <div className="px-sidebar-stack" data-testid="extensions-tab">
      <div className="px-row-between">
        <span className="px-label">Skills &amp; Packs</span>
        <div className="px-row-gap">
          {onOpenArmory ? (
            <PixelButton variant={ButtonVariant.Secondary} onClick={onOpenArmory}>
              <span>Open Armory</span>
            </PixelButton>
          ) : null}
          <PixelButton variant={ButtonVariant.Ghost} disabled={loading || busyKey !== null} onClick={() => void loadAll()}>
            <PixelIcon name={PixelIconName.Refresh} />
            <span>{loading ? "Refreshing…" : "Refresh"}</span>
          </PixelButton>
        </div>
      </div>

      {focusTarget ? <div className="px-muted">Focused: {focusTarget}</div> : null}
      {error ? (
        <PixelFrame variant={FrameVariant.Alert} className="px-editor-card">
          <div className="px-muted" role="alert">{error}</div>
        </PixelFrame>
      ) : null}
      {notice ? <div className="px-muted" data-testid="extensions-notice">{notice}</div> : null}

      <div className="px-label">Installed Skills ({skills.length})</div>
      {skills.length === 0 ? (
        <div className="px-muted">No skills installed yet.</div>
      ) : (
        <ul className="px-list" data-testid="extensions-skills-list">
          {skills.map((skill) => {
            const isFocused = matchesSkillFocus(skill, parsedFocus);
            return (
              <li
                key={skill.name}
                ref={isFocused ? focusedItemRef : undefined}
                data-focused={isFocused ? "true" : undefined}
                className={isFocused ? "px-list-item px-editor-card--focused" : "px-list-item"}
              >
                <div className="px-row-between">
                  <strong>{skill.name}</strong>
                  <div className="px-row-gap">
                    <PixelBadge tone={skill.enabled ? BadgeTone.Ready : BadgeTone.Off}>
                      {skill.enabled ? "Enabled" : "Disabled"}
                    </PixelBadge>
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      disabled={busyKey !== null}
                      onClick={() => void handleToggleSkill(skill)}
                    >
                      <span>{skill.enabled ? "Disable" : "Enable"}</span>
                    </PixelButton>
                  </div>
                </div>
                {skill.description ? <div className="px-muted">{skill.description}</div> : null}
              </li>
            );
          })}
        </ul>
      )}

      <div className="px-label">Discover Catalog ({catalogItems.length})</div>
      {catalogItems.length === 0 ? (
        <div className="px-muted">No catalog items available.</div>
      ) : (
        <ul className="px-list" data-testid="extensions-catalog-list">
          {catalogItems.map((item) => {
            const isFocused = matchesCatalogFocus(item, parsedFocus, matchedInSkills);
            return (
              <li
                key={`${item.type}:${item.catalog_id ?? item.extension_id ?? item.name}`}
                ref={isFocused ? focusedItemRef : undefined}
                data-focused={isFocused ? "true" : undefined}
                className={isFocused ? "px-list-item px-editor-card--focused" : "px-list-item"}
              >
                <div className="px-row-between">
                  <strong>{item.name}</strong>
                  <div className="px-row-gap">
                    <PixelBadge tone={item.installed ? BadgeTone.Ready : BadgeTone.Off}>
                      {item.installed ? "Installed" : item.type}
                    </PixelBadge>
                    {!item.installed && item.bundled !== false ? (
                      <PixelButton
                        variant={ButtonVariant.Primary}
                        disabled={busyKey !== null}
                        onClick={() => void handleInstallCatalogItem(item)}
                      >
                        <span>Install</span>
                      </PixelButton>
                    ) : null}
                  </div>
                </div>
                {item.description ? <div className="px-muted">{item.description}</div> : null}
              </li>
            );
          })}
        </ul>
      )}

      <SkillPackageInstallerCard bridge={bridge} onInstalled={() => void loadAll()} />
    </div>
  );
}
