import { AUTH_REQUIRED_EVENT } from "./operatorAuthEvents";
import { announceInterfaceDomainBlock } from "./interfaceDomainBlock";

/**
 * Send an API request with the operator session cookie attached.
 *
 * The local cockpit and backend use different ports, so fetch's default
 * `same-origin` credentials mode would silently omit the authenticated cookie.
 * Keeping this at one boundary also lets an expired/revoked session return the
 * mounted cockpit to its login screen without putting tokens in JavaScript.
 */
export type ApiFetchInit = RequestInit & { authRequired?: boolean };

export async function apiFetch(input: RequestInfo | URL, init: ApiFetchInit = {}): Promise<Response> {
  const { authRequired = true, ...requestInit } = init;
  const response = await fetch(input, {
    ...requestInit,
    credentials: requestInit.credentials ?? "include",
  });
  if (authRequired && response.status === 401 && typeof window !== "undefined") {
    window.dispatchEvent(new Event(AUTH_REQUIRED_EVENT));
  }
  if (response.status === 503) {
    // A route whose interface domain is not active answers a typed 503 (#1208);
    // the cockpit banner renders it. The caller still gets the response unchanged.
    await announceInterfaceDomainBlock(response);
  }
  return response;
}
