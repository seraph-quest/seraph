import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import {
  MAX_BUNDLE_JSON_BYTES,
  SkillPackageInstallerCard,
} from "./SkillPackageInstallerCard";

function makeBridge(apiFetch: SeraphHostBridge["apiFetch"]): SeraphHostBridge {
  return { apiFetch } as unknown as SeraphHostBridge;
}

const SAMPLE_BUNDLE = {
  package_id: "safe-helper-pack",
  version: "1.0.0",
  files: [
    {
      path: "SKILL.md",
      content: "---\nname: Safe Helper\ndescription: Local helper\n---\nHelp cleanly.\n",
    },
  ],
  auto_update: false,
  grants_authority: false,
};

const SAMPLE_SHA = "a".repeat(64);
const SAMPLE_REVIEW = "b".repeat(64);

describe("SkillPackageInstallerCard", () => {
  it("inspects a pasted bundle, shows SHA-256 and notices, then installs with exact digests", async () => {
    const onInstalled = vi.fn();
    const apiFetch = vi.fn().mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === "/api/skills/packages/inspect" && init?.method === "POST") {
        return new Response(
          JSON.stringify({
            phase: "inspected",
            package_id: "safe-helper-pack",
            version: "1.0.0",
            package_sha256: SAMPLE_SHA,
            review_digest: SAMPLE_REVIEW,
            expected_sha256_verified: false,
            file_count: 1,
            total_bytes: 64,
            highest_severity: "info",
            has_critical_findings: false,
            update_frozen: false,
            freeze_reason: null,
            can_install: true,
            findings: [
              {
                category: "external_url",
                severity: "warn",
                code: "external_url_reference",
                message: "[SKILL.md] Sample finding.",
              },
            ],
            parsed_skills: [
              {
                name: "Safe Helper",
                path: "SKILL.md",
                content_sha256: "c".repeat(64),
                requires_tools: [],
              },
            ],
            auto_update: false,
            grants_authority: false,
            runtime_authority_granted: [],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url === "/api/skills/packages/install" && init?.method === "POST") {
        const sent = JSON.parse(String(init.body));
        expect(sent.expected_sha256).toBe(SAMPLE_SHA);
        expect(sent.review_digest).toBe(SAMPLE_REVIEW);
        expect(sent.bundle.package_id).toBe("safe-helper-pack");
        return new Response(
          JSON.stringify({
            phase: "installed",
            package_id: "safe-helper-pack",
            version: "1.0.0",
            package_sha256: SAMPLE_SHA,
            review_digest: SAMPLE_REVIEW,
            install_dir: "extensions/workspace-capabilities/skills/packages/safe-helper-pack/1.0.0",
            pin_receipt_path:
              "extensions/workspace-capabilities/skills/packages/safe-helper-pack/1.0.0/.pin.json",
            files_written: ["SKILL.md"],
            pinned_skills: { "Safe Helper": "c".repeat(64) },
            auto_update: false,
            grants_authority: false,
            runtime_authority_granted: [],
          }),
          { status: 201, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response("{}", { status: 404 });
    });

    render(<SkillPackageInstallerCard bridge={makeBridge(apiFetch)} onInstalled={onInstalled} />);

    const installBtn = screen.getByRole("button", { name: "Install Pinned Package" });
    expect(installBtn).toBeDisabled();

    fireEvent.change(screen.getByTestId("skill-package-json-input"), {
      target: { value: JSON.stringify(SAMPLE_BUNDLE) },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect Package" }));

    expect(await screen.findByTestId("skill-package-sha256")).toHaveTextContent(SAMPLE_SHA);
    expect(screen.getByTestId("skill-package-review-digest")).toHaveTextContent(SAMPLE_REVIEW);
    expect(screen.getByTestId("skill-package-guarantees")).toHaveTextContent(
      "zero authority / no auto-update",
    );
    expect(screen.getByTestId("skill-package-findings")).toHaveTextContent("external_url_reference");
    expect(installBtn).not.toBeDisabled();

    fireEvent.click(installBtn);
    await waitFor(() => {
      expect(screen.getByTestId("skill-package-installed")).toHaveTextContent(
        "Installed safe-helper-pack@1.0.0",
      );
    });
    expect(installBtn).toBeDisabled();
    expect(onInstalled).toHaveBeenCalledTimes(1);
  });

  it("clears prior inspection when JSON changes and blocks install when frozen/critical", async () => {
    const apiFetch = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          phase: "inspected",
          package_id: "bad-pack",
          version: "1.0.0",
          package_sha256: SAMPLE_SHA,
          review_digest: SAMPLE_REVIEW,
          expected_sha256_verified: false,
          file_count: 1,
          total_bytes: 32,
          highest_severity: "critical",
          has_critical_findings: true,
          update_frozen: true,
          freeze_reason: "Digest changed.",
          can_install: false,
          findings: [],
          parsed_skills: [],
          auto_update: false,
          grants_authority: false,
          runtime_authority_granted: [],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );

    render(<SkillPackageInstallerCard bridge={makeBridge(apiFetch)} />);
    const input = screen.getByTestId("skill-package-json-input");
    fireEvent.change(input, { target: { value: JSON.stringify(SAMPLE_BUNDLE) } });
    fireEvent.click(screen.getByRole("button", { name: "Inspect Package" }));

    expect(await screen.findByTestId("skill-package-frozen")).toHaveTextContent("Digest changed.");
    expect(screen.getByRole("button", { name: "Install Pinned Package" })).toBeDisabled();

    fireEvent.change(input, { target: { value: "{}" } });
    expect(screen.queryByTestId("skill-package-inspection")).not.toBeInTheDocument();
  });

  it("rejects oversized local JSON bundle files client-side and clears stale JSON", async () => {
    const apiFetch = vi.fn();
    render(<SkillPackageInstallerCard bridge={makeBridge(apiFetch)} />);
    const textarea = screen.getByTestId("skill-package-json-input");
    fireEvent.change(textarea, { target: { value: JSON.stringify(SAMPLE_BUNDLE) } });

    const oversized = new File(["a".repeat(MAX_BUNDLE_JSON_BYTES + 1)], "huge.json", {
      type: "application/json",
    });
    fireEvent.change(screen.getByTestId("skill-package-file-input"), {
      target: { files: [oversized] },
    });

    expect(await screen.findByTestId("skill-package-error")).toHaveTextContent("exceeds");
    expect(textarea).toHaveValue("");
    expect(apiFetch).not.toHaveBeenCalled();
  });
});
