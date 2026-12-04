import { CONNECTOR_CALLBACK_PATH, connectorsApi } from "./connectorsApi";
import { openSettingsSection } from "./settingsNavigation";

/**
 * The provider sends the operator back to `/connectors/callback?state=…&code=…`
 * (#1309 slice 5). The cockpit hands that answer to the backend once, clears it
 * from the address bar first so a reload never reuses it, and opens Accounts.
 */
export async function handleConnectorCallback(location: Location = window.location,
  history: History = window.history, api = connectorsApi): Promise<boolean> {
  if (location.pathname !== CONNECTOR_CALLBACK_PATH) return false;
  const query = new URLSearchParams(location.search);
  const state = query.get("state");
  const code = query.get("code");
  const error = query.get("error");
  history.replaceState(null, "", "/");
  if (state) {
    try {
      await api.callback(code ? { state, code } : { state, error: error || "no_code" });
    } catch {
      // The card shows the connection's state; a refused callback consumed nothing.
    }
  }
  openSettingsSection("connectors");
  return true;
}
