import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { SchemaFieldGroup, SchemaFieldInput } from "../types";
import { SchemaConfigForm, STORED_SECRET_SENTINEL } from "./SchemaConfigForm";

describe("SchemaConfigForm", () => {
  it("renders data vs options groups, validates required/URL fields, preserves stored secrets, and runs test connection", async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    const onTestConnection = vi.fn().mockResolvedValue({
      ok: true,
      message: "MCP server reachable",
      latency_ms: 14,
    });

    render(
      <SchemaConfigForm
        title="Leitro MCP"
        fields={[
          {
            key: "endpoint_url",
            label: "Endpoint URL",
            input: SchemaFieldInput.Url,
            group: SchemaFieldGroup.Data,
            required: true,
            help_md: "Enter your local MCP URL.",
          },
          {
            key: "api_token",
            label: "API Token",
            input: SchemaFieldInput.Password,
            group: SchemaFieldGroup.Data,
            required: true,
            sensitive: true,
            hasStoredSecret: true,
          },
          {
            key: "cadence",
            label: "Sync Cadence",
            input: SchemaFieldInput.Select,
            group: SchemaFieldGroup.Options,
            options: ["hourly", "daily"],
          },
        ]}
        initialValues={{
          endpoint_url: "",
          api_token: STORED_SECRET_SENTINEL,
          cadence: "daily",
        }}
        onSubmit={onSubmit}
        onTestConnection={onTestConnection}
      />,
    );

    expect(screen.getByTestId("schema-group-data")).toBeInTheDocument();
    expect(screen.getByTestId("schema-group-options")).toBeInTheDocument();
    expect(screen.getByText("Enter your local MCP URL.")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("Stored secret — leave blank to keep")).toBeInTheDocument();

    // Submit empty required URL -> validation error
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Endpoint URL is required.")).toBeInTheDocument();
    expect(onSubmit).not.toHaveBeenCalled();

    // Enter invalid URL -> validation error
    fireEvent.change(screen.getByLabelText("Endpoint URL"), { target: { value: "not-a-url" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Endpoint URL must be a valid http(s) URL.")).toBeInTheDocument();

    // Enter valid URL -> Test Connection + Save omits unchanged stored secret
    fireEvent.change(screen.getByLabelText("Endpoint URL"), {
      target: { value: "http://127.0.0.1:9191/mcp" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Test Connection" }));
    await waitFor(() => {
      expect(screen.getByTestId("schema-test-receipt")).toHaveTextContent("MCP server reachable (14ms)");
    });

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith({
        endpoint_url: "http://127.0.0.1:9191/mcp",
        cadence: "daily",
      });
    });

    // Editing a field clears stale test receipt
    fireEvent.change(screen.getByLabelText("Endpoint URL"), {
      target: { value: "https://user:pass@example.com/mcp" },
    });
    expect(screen.queryByTestId("schema-test-receipt")).not.toBeInTheDocument();

    // Embedded credentials in URL are rejected
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Endpoint URL must be a valid http(s) URL.")).toBeInTheDocument();
  });

  it("handles password fields without sensitive flag, blocks literal sentinel, and surfaces onSubmit error", async () => {
    const onSubmit = vi.fn().mockRejectedValue(new Error("Save failed on server"));
    render(
      <SchemaConfigForm
        fields={[
          {
            key: "bot_secret",
            label: "Bot Secret",
            input: SchemaFieldInput.Password,
            required: true,
            hasStoredSecret: true,
          },
        ]}
        initialValues={{ bot_secret: STORED_SECRET_SENTINEL }}
        onSubmit={onSubmit}
      />,
    );
    expect(screen.getByPlaceholderText("Stored secret — leave blank to keep")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Bot Secret"), { target: { value: STORED_SECRET_SENTINEL } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Bot Secret cannot use the reserved placeholder value.")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Bot Secret"), { target: { value: "new-token" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByTestId("schema-submit-error")).toHaveTextContent("Save failed on server");
  });
});
