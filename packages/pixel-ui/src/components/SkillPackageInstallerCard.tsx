import { useState, type ChangeEvent } from "react";
import { BadgeTone, ButtonVariant, FrameVariant, PixelIconName } from "../types";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

export const MAX_BUNDLE_JSON_BYTES = 1024 * 1024;

export enum SkillPackageUiPhase {
  Idle = "idle",
  Inspecting = "inspecting",
  Inspected = "inspected",
  Installing = "installing",
  Installed = "installed",
}

export enum SkillPackageTrustSeverity {
  Info = "info",
  Warn = "warn",
  High = "high",
  Critical = "critical",
}

export interface SkillPackageTrustFinding {
  category: string;
  severity: SkillPackageTrustSeverity;
  code: string;
  message: string;
  excerpt?: string;
  line_number?: number | null;
}

export interface SkillPackageParsedSkill {
  name: string;
  path: string;
  content_sha256: string;
  requires_tools: string[];
  existing_pinned_digest?: string | null;
}

export interface SkillPackageInspectionReport {
  phase: "inspected";
  package_id: string;
  version: string;
  package_sha256: string;
  review_digest: string;
  expected_sha256_verified: boolean;
  file_count: number;
  total_bytes: number;
  highest_severity: SkillPackageTrustSeverity;
  has_critical_findings: boolean;
  update_frozen: boolean;
  freeze_reason?: string | null;
  can_install: boolean;
  findings: SkillPackageTrustFinding[];
  parsed_skills: SkillPackageParsedSkill[];
  auto_update: false;
  grants_authority: false;
  runtime_authority_granted: string[];
}

export interface SkillPackageInstallResult {
  phase: "installed";
  package_id: string;
  version: string;
  package_sha256: string;
  review_digest: string;
  install_dir: string;
  pin_receipt_path: string;
  files_written: string[];
  pinned_skills: Record<string, string>;
  auto_update: false;
  grants_authority: false;
  runtime_authority_granted: string[];
}

export interface SkillPackageInstallerCardProps {
  bridge: SeraphHostBridge;
  onInstalled?: () => void;
}

function severityTone(severity: SkillPackageTrustSeverity): BadgeTone {
  switch (severity) {
    case SkillPackageTrustSeverity.Critical:
      return BadgeTone.Blocked;
    case SkillPackageTrustSeverity.High:
    case SkillPackageTrustSeverity.Warn:
      return BadgeTone.NeedsYou;
    case SkillPackageTrustSeverity.Info:
    default:
      return BadgeTone.Ready;
  }
}

async function readApiErrorDetail(resp: Response): Promise<string> {
  try {
    const body = (await resp.json()) as { detail?: unknown };
    const detail = body.detail;
    if (typeof detail === "string" && detail.trim()) {
      return detail;
    }
    if (detail && typeof detail === "object") {
      const record = detail as { code?: unknown; message?: unknown };
      const code = typeof record.code === "string" ? record.code : "";
      const message = typeof record.message === "string" ? record.message : "";
      if (message && code) return `${message} (${code})`;
      if (message) return message;
      if (code) return code;
    }
  } catch {
    // Fall back to HTTP status message below.
  }
  return `Request failed (HTTP ${resp.status}).`;
}

function parseBundleJson(raw: string): { bundle: Record<string, unknown> } | { error: string } {
  const trimmed = raw.trim();
  if (!trimmed) {
    return { error: "Load a local .json bundle file or paste a skill-package manifest JSON." };
  }
  const byteSize = new TextEncoder().encode(trimmed).byteLength;
  if (byteSize > MAX_BUNDLE_JSON_BYTES) {
    return { error: `Bundle JSON exceeds the ${MAX_BUNDLE_JSON_BYTES} byte limit.` };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch (err) {
    return { error: `Invalid JSON: ${err instanceof Error ? err.message : String(err)}` };
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { error: "Bundle JSON must be an object." };
  }
  return { bundle: parsed as Record<string, unknown> };
}

export function SkillPackageInstallerCard({ bridge, onInstalled }: SkillPackageInstallerCardProps) {
  const [rawJson, setRawJson] = useState("");
  const [selectedFileName, setSelectedFileName] = useState<string | null>(null);
  const [phase, setPhase] = useState<SkillPackageUiPhase>(SkillPackageUiPhase.Idle);
  const [inspection, setInspection] = useState<SkillPackageInspectionReport | null>(null);
  const [inspectedBundle, setInspectedBundle] = useState<Record<string, unknown> | null>(null);
  const [installResult, setInstallResult] = useState<SkillPackageInstallResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  const busy =
    phase === SkillPackageUiPhase.Inspecting || phase === SkillPackageUiPhase.Installing;

  const resetReview = () => {
    setInspection(null);
    setInspectedBundle(null);
    setInstallResult(null);
    setPhase(SkillPackageUiPhase.Idle);
  };

  const handleJsonChange = (nextValue: string) => {
    setRawJson(nextValue);
    setError(null);
    resetReview();
  };

  const handleFileChange = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    setError(null);
    resetReview();
    if (file.size > MAX_BUNDLE_JSON_BYTES) {
      setRawJson("");
      setSelectedFileName(null);
      setError(`Selected file "${file.name}" exceeds the ${MAX_BUNDLE_JSON_BYTES} byte limit.`);
      return;
    }
    try {
      const text = await file.text();
      setSelectedFileName(file.name);
      setRawJson(text);
    } catch (err) {
      setRawJson("");
      setSelectedFileName(null);
      setError(`Failed to read file "${file.name}": ${String(err)}`);
    }
  };

  const handleInspect = async () => {
    setError(null);
    setInstallResult(null);
    const parsed = parseBundleJson(rawJson);
    if ("error" in parsed) {
      setInspection(null);
      setInspectedBundle(null);
      setError(parsed.error);
      return;
    }
    setPhase(SkillPackageUiPhase.Inspecting);
    try {
      const resp = await bridge.apiFetch("/api/skills/packages/inspect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ bundle: parsed.bundle }),
      });
      if (!resp.ok) {
        setInspection(null);
        setInspectedBundle(null);
        setPhase(SkillPackageUiPhase.Idle);
        setError(await readApiErrorDetail(resp));
        return;
      }
      const report = (await resp.json()) as SkillPackageInspectionReport;
      setInspection(report);
      setInspectedBundle(parsed.bundle);
      setPhase(SkillPackageUiPhase.Inspected);
    } catch (err) {
      setInspection(null);
      setInspectedBundle(null);
      setPhase(SkillPackageUiPhase.Idle);
      setError(`Failed to inspect package: ${String(err)}`);
    }
  };

  const handleInstall = async () => {
    if (!inspection || !inspectedBundle || !inspection.can_install) return;
    setError(null);
    setPhase(SkillPackageUiPhase.Installing);
    try {
      const resp = await bridge.apiFetch("/api/skills/packages/install", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          bundle: inspectedBundle,
          expected_sha256: inspection.package_sha256,
          review_digest: inspection.review_digest,
        }),
      });
      if (!resp.ok) {
        setPhase(SkillPackageUiPhase.Inspected);
        setError(await readApiErrorDetail(resp));
        return;
      }
      const result = (await resp.json()) as SkillPackageInstallResult;
      setInstallResult(result);
      setPhase(SkillPackageUiPhase.Installed);
      onInstalled?.();
    } catch (err) {
      setPhase(SkillPackageUiPhase.Inspected);
      setError(`Failed to install pinned package: ${String(err)}`);
    }
  };

  const pinnedSkillEntries = installResult ? Object.entries(installResult.pinned_skills) : [];

  return (
    <PixelFrame variant={FrameVariant.Recessed} className="px-editor-card">
      <div className="px-sidebar-stack" data-testid="skill-package-installer-card">
        <div className="px-row-between">
          <span className="px-label">Pinned Skill Package Installer</span>
          <div className="px-row-gap">
            <PixelBadge tone={BadgeTone.Off}>No Auto-Update</PixelBadge>
            <PixelBadge tone={BadgeTone.Off}>Zero Authority</PixelBadge>
          </div>
        </div>

        <div className="px-muted">
          Load a local JSON skill-package bundle (max 1 MiB) or paste its manifest JSON. Packages
          are SHA-256 and version-pinned on disk with zero ambient authority and zero auto-update.
        </div>

        <div className="px-row-gap">
          <label className="px-muted">
            Local bundle (.json):{" "}
            <input
              type="file"
              accept=".json,application/json"
              disabled={busy}
              data-testid="skill-package-file-input"
              onChange={(event) => void handleFileChange(event)}
            />
          </label>
          {selectedFileName ? (
            <span className="px-muted" data-testid="skill-package-file-name">
              {selectedFileName}
            </span>
          ) : null}
        </div>

        <textarea
          value={rawJson}
          disabled={busy}
          rows={6}
          placeholder='{"package_id":"my-skill-pack","version":"1.0.0","files":[{"path":"SKILL.md","content":"..."}],"auto_update":false,"grants_authority":false}'
          data-testid="skill-package-json-input"
          onChange={(event) => handleJsonChange(event.target.value)}
        />

        <div className="px-row-gap">
          <PixelButton
            variant={ButtonVariant.Secondary}
            disabled={busy}
            onClick={() => void handleInspect()}
          >
            <PixelIcon name={PixelIconName.Shield} />
            <span>
              {phase === SkillPackageUiPhase.Inspecting ? "Inspecting…" : "Inspect Package"}
            </span>
          </PixelButton>
          <PixelButton
            variant={ButtonVariant.Primary}
            disabled={
              busy ||
              !inspection ||
              !inspection.can_install ||
              inspection.update_frozen ||
              inspection.has_critical_findings ||
              phase === SkillPackageUiPhase.Installed
            }
            onClick={() => void handleInstall()}
          >
            <PixelIcon name={PixelIconName.Check} />
            <span>
              {phase === SkillPackageUiPhase.Installing
                ? "Installing…"
                : "Install Pinned Package"}
            </span>
          </PixelButton>
        </div>

        {error ? (
          <PixelFrame variant={FrameVariant.Alert} className="px-editor-card">
            <div className="px-muted" role="alert" data-testid="skill-package-error">
              {error}
            </div>
          </PixelFrame>
        ) : null}

        {inspection ? (
          <div className="px-sidebar-stack" data-testid="skill-package-inspection">
            <div className="px-row-between">
              <strong>
                {inspection.package_id}@{inspection.version}
              </strong>
              <PixelBadge tone={severityTone(inspection.highest_severity)}>
                {inspection.highest_severity}
              </PixelBadge>
            </div>
            <div className="px-muted">
              Package SHA-256: <code data-testid="skill-package-sha256">{inspection.package_sha256}</code>
            </div>
            <div className="px-muted">
              Review digest: <code data-testid="skill-package-review-digest">{inspection.review_digest}</code>
            </div>
            <div className="px-muted" data-testid="skill-package-guarantees">
              Files: {inspection.file_count} ({inspection.total_bytes} bytes) · auto_update=
              {String(inspection.auto_update)} · grants_authority=
              {String(inspection.grants_authority)} (zero authority / no auto-update)
            </div>
            {inspection.update_frozen ? (
              <div className="px-muted" role="alert" data-testid="skill-package-frozen">
                Update frozen: {inspection.freeze_reason ?? "Re-approval required."}
              </div>
            ) : null}
            {inspection.parsed_skills.length > 0 ? (
              <div className="px-muted" data-testid="skill-package-parsed-skills">
                Parsed skills:{" "}
                {inspection.parsed_skills.map((skill) => `${skill.name} (${skill.path})`).join(", ")}
              </div>
            ) : null}
            {inspection.findings.length > 0 ? (
              <ul className="px-list" data-testid="skill-package-findings">
                {inspection.findings.map((finding, idx) => (
                  <li
                    key={`${finding.category}:${finding.code}:${finding.line_number ?? "x"}:${idx}`}
                    className="px-list-item"
                  >
                    <div className="px-row-between">
                      <strong>{finding.code}</strong>
                      <PixelBadge tone={severityTone(finding.severity)}>
                        {finding.severity}
                      </PixelBadge>
                    </div>
                    <div className="px-muted">{finding.message}</div>
                  </li>
                ))}
              </ul>
            ) : (
              <div className="px-muted" data-testid="skill-package-findings-empty">
                Static trust-diff scan reported zero findings.
              </div>
            )}
          </div>
        ) : null}

        {installResult ? (
          <div className="px-sidebar-stack" data-testid="skill-package-installed">
            <div className="px-row-between">
              <strong>
                Installed {installResult.package_id}@{installResult.version}
              </strong>
              <PixelBadge tone={BadgeTone.Ready}>Pinned</PixelBadge>
            </div>
            <div className="px-muted">
              Location: <code>{installResult.install_dir}</code>
            </div>
            <div className="px-muted">
              Pinned SHA-256: <code>{installResult.package_sha256}</code>
            </div>
            <div className="px-muted">
              auto_update={String(installResult.auto_update)} · grants_authority=
              {String(installResult.grants_authority)}
              {pinnedSkillEntries.length > 0
                ? ` · Pinned skills: ${pinnedSkillEntries.map(([name]) => name).join(", ")}`
                : ""}
            </div>
          </div>
        ) : null}
      </div>
    </PixelFrame>
  );
}
