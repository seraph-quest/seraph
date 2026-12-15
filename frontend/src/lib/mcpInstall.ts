import { ConnectorRequestError } from "./connectorsApi";

/**
 * The one way to add an MCP server from the cockpit (#1309 S6): through the
 * Accounts card's install route, which adds it off, with no tool allowed and
 * no credential. Shared by the Accounts form and the MCP servers card.
 */

export const MCP_SERVER_NAME = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;
export const MCP_INSTALLED = "Added. It's off and can't do anything until you allow it on its Accounts card.";

export function mcpInstallFailure(failure: unknown): string {
  if (failure instanceof ConnectorRequestError) {
    if (failure.code === "mcp_server_exists") return "A server with that name is already added. Nothing changed.";
    if (failure.code === "mcp_endpoint_refused") return "Seraph won't connect to that address. Nothing changed.";
    if (failure.status === 422) return "Use a name of letters, numbers, dots, dashes or underscores. Nothing changed.";
    return "Couldn't add the server. Nothing changed.";
  }
  return "Couldn't reach Seraph to add the server. Nothing changed.";
}
