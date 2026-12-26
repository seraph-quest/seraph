"""Browser automation tool — extracts content from web pages using Playwright."""

import asyncio
import logging
from typing import Callable
from urllib.parse import urlparse, urlsplit, urlunparse

from smolagents import tool

from config.settings import settings
from src.audit.runtime import log_integration_event_sync, log_integration_timeout_event_sync
from src.security.site_policy import SiteAccessDecision, evaluate_site_access

logger = logging.getLogger(__name__)


def _safe_url_for_error(url: str) -> str:
    """Keep browser errors useful without returning URL credentials or queries."""
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        if not parsed.scheme or not hostname:
            return "the requested URL"
        netloc = hostname
        try:
            port = parsed.port
        except ValueError:
            return "the requested URL"
        if ":" in hostname and not hostname.startswith("["):
            netloc = f"[{hostname}]"
        if port is not None:
            netloc = f"{netloc}:{port}"
        query = "redacted" if parsed.query else ""
        return urlunparse((parsed.scheme, netloc, parsed.path or "", "", query, ""))
    except ValueError:
        return "the requested URL"


def redact_browser_error(content: object) -> str:
    """Redact URL credentials/query values and inline tokens in provider-generated error text."""
    from src.audit.formatting import sanitize_inline_secrets

    return sanitize_inline_secrets(str(content or ""))


def _browser_details(url: str, action: str, decision: SiteAccessDecision | None = None) -> dict[str, object]:
    parsed = urlparse(url)
    details: dict[str, str | bool] = {
        "hostname": parsed.hostname or "",
        "scheme": parsed.scheme or "",
        "action": action,
    }
    if decision is not None:
        details["site_policy_reason"] = decision.reason or ""
        details["site_policy_rule"] = decision.matched_rule or ""
        details["site_allowlist_active"] = decision.allowlist_active
        details["resolved_addresses"] = list(decision.resolved_addresses)
    return details


def _blocked_site_message(decision: SiteAccessDecision) -> str:
    if decision.reason == "internal_private":
        return "Error: Access to internal/private network addresses is not allowed."
    if decision.reason == "blocklisted_domain":
        return f"Error: Access to '{decision.hostname}' is blocked by site policy."
    if decision.reason == "not_allowlisted":
        return f"Error: Access to '{decision.hostname}' is not permitted by the browser site allowlist."
    return "Error: URL could not be evaluated by site policy."


def _normalize_request_origin(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return ""
    if parts.username is not None or parts.password is not None:
        return ""
    scheme = parts.scheme.lower()
    if not scheme or not parts.hostname:
        return ""
    host = parts.hostname.lower()
    formatted_host = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80 if scheme == "http" else None
    port_suffix = f":{port}" if port is not None and port != default_port else ""
    return f"{scheme}://{formatted_host}{port_suffix}"


async def _route_guarded_browser_request(
    route,
    request,
    *,
    allowed_origins: tuple[str, ...] | None = None,
) -> None:
    decision = evaluate_site_access(request.url, resolve_dns=True)
    if not decision.allowed:
        logger.warning(
            "Blocked browser request by site policy: url=%s reason=%s resolved=%s",
            _safe_url_for_error(request.url),
            decision.reason,
            decision.resolved_addresses,
        )
        await route.abort()
        return
    if allowed_origins is not None:
        request_origin = _normalize_request_origin(request.url)
        normalized_allowlist = {_normalize_request_origin(item) for item in allowed_origins}
        if not request_origin or request_origin not in normalized_allowlist:
            logger.warning(
                "Blocked dedicated browser request outside allowed_origins: url=%s origin=%s",
                _safe_url_for_error(request.url),
                request_origin or "(invalid)",
            )
            await route.abort()
            return
    await route.continue_()


async def _browse(url: str, action: str) -> str:
    """Async Playwright browsing implementation."""
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        )
        page = await context.new_page()
        await page.route("**/*", _route_guarded_browser_request)

        try:
            response = await page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=settings.browser_timeout * 1000,
            )
            final_url = getattr(response, "url", None) or page.url
            final_decision = evaluate_site_access(str(final_url), resolve_dns=True)
            if not final_decision.allowed:
                raise PermissionError(_blocked_site_message(final_decision))
            # Wait a bit for dynamic content
            await page.wait_for_timeout(1000)

            if action == "screenshot":
                screenshot = await page.screenshot(type="png")
                import base64
                encoded = base64.b64encode(screenshot).decode("utf-8")
                return f"Screenshot captured ({len(screenshot)} bytes). Base64 data: {encoded}"

            elif action == "html":
                html = await page.content()
                if len(html) > 50000:
                    html = html[:50000] + "\n... (truncated)"
                return html

            else:  # "extract" — default
                # Remove script/style tags, get text content
                text = await page.evaluate("""() => {
                    const scripts = document.querySelectorAll('script, style, nav, footer, header');
                    scripts.forEach(el => el.remove());
                    return document.body.innerText;
                }""")
                if len(text) > 20000:
                    text = text[:20000] + "\n... (truncated)"
                return text if text.strip() else "(page had no readable text content)"

        finally:
            await browser.close()


# #1327: set in the wrapper's admission scope once the browser seam admitted this call.
_ADMITTED_KEY = "browser_seam_admitted"


def _audit_seam_block(reason: str, details: dict) -> None:
    log_integration_event_sync(
        integration_type="browser",
        name="playwright",
        outcome="blocked",
        details={**details, "error": reason},
    )


def browser_call_admission(arguments: dict) -> Callable[[], None] | None:
    """The browser seam admission of one browse call (#1327, ``get_capability_admission``).

    The approval wrapper runs the returned check inside the approval's consuming
    transaction (a refusal leaves the approval approved and unconsumed); the
    authority wrapper runs it as the last step before the call. An admitted call
    is marked in its own invocation's admission scope, so ``browse_webpage``
    does not ask the seam again: a seam that closes after admission cannot stop
    admitted work. The scope is captured here because the check may run in the
    consuming transaction's thread. A refusal raises ``BrowserCapabilityUnavailable``
    carrying its ``blocked`` audit as ``after_refusal``, which the wrapper writes
    after the refusal left any transaction.
    """
    from src.runtime_plugins.browser_seam import BrowserCapabilityUnavailable, require, task_call_admitted
    from src.tools.approval import current_admission_scope
    if task_call_admitted():
        # A general-task step its claim admitted (``hold_native_claim``) runs to the end.
        return None
    scope = current_admission_scope()
    url = str(arguments.get("url") or "")
    action = str(arguments.get("action") or arguments.get("capture") or "extract")

    def admit() -> None:
        try:
            require()
        except BrowserCapabilityUnavailable as exc:
            # This check may run inside an approval's consuming writer, where nothing
            # else is written: the wrapper runs the audit once the refusal has left
            # every transaction (``tools.approval._after_admission_refusal``).
            reason = exc.reason
            exc.after_refusal = lambda: _audit_seam_block(reason, _browser_details(url, action))
            raise
        if scope is not None:
            scope[_ADMITTED_KEY] = True
    return admit


def _seam_admitted() -> bool:
    """Whether a wrapper or a general-task claim already admitted this call (consumes a wrapper mark)."""
    from src.runtime_plugins.browser_seam import task_call_admitted
    if task_call_admitted():
        return True
    from src.tools.approval import current_admission_scope
    scope = current_admission_scope()
    return scope is not None and bool(scope.pop(_ADMITTED_KEY, False))


def _run_browse_sync(url: str, action: str) -> str:
    """Bridge the async browser implementation into the thread pool."""
    return asyncio.run(_browse(url, action))


@tool
def browse_webpage(url: str, action: str = "extract") -> str:
    """Browse a webpage and extract its content.

    Use this tool to visit web pages, read articles, check documentation,
    or gather information from any URL. This uses a real browser so it
    works with JavaScript-rendered pages.

    Args:
        url: The full URL to visit (must start with http:// or https://).
        action: What to do with the page. Options:
            - "extract" (default): Get the readable text content.
            - "html": Get the raw HTML source.
            - "screenshot": Take a screenshot of the page.

    Returns:
        The page content based on the chosen action.
    """
    if not url.startswith(("http://", "https://")):
        return "Error: URL must start with http:// or https://"

    decision = evaluate_site_access(url, resolve_dns=True)
    if not decision.allowed:
        log_integration_event_sync(
            integration_type="browser",
            name="playwright",
            outcome="blocked",
            details=_browser_details(url, action, decision),
        )
        return _blocked_site_message(decision)

    if action not in ("extract", "html", "screenshot"):
        return f"Error: action must be 'extract', 'html', or 'screenshot', got '{action}'"

    # #1327: browser capability runs only while its seam is active. A call a
    # wrapper already admitted runs on; any other call (unwrapped, or a direct
    # caller such as evidence collection) is decided here, right before the
    # browser starts. A refusal blocks this tool and nothing else.
    if not _seam_admitted():
        from src.runtime_plugins.browser_seam import browser_seam
        block = browser_seam.evaluate()
        if block is not None:
            _audit_seam_block(block.reason, _browser_details(url, action, decision))
            return f"Error: browser capability is unavailable ({block.reason})."

    try:
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
    except Exception:  # pragma: no cover - playwright import failures are handled below
        PlaywrightTimeoutError = TimeoutError

    try:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as pool:
            result = pool.submit(_run_browse_sync, url, action).result()
        log_integration_event_sync(
            integration_type="browser",
            name="playwright",
            outcome="succeeded",
            details=_browser_details(url, action, decision),
        )
        return result
    except (TimeoutError, PlaywrightTimeoutError):
        log_integration_timeout_event_sync(
            integration_type="browser",
            name="playwright",
            details={
                **_browser_details(url, action, decision),
                "timeout_seconds": settings.browser_timeout,
                "error": "browser_timeout",
            },
        )
        logger.exception("Browser automation timed out for %s", _safe_url_for_error(url))
        return f"Error: browsing {_safe_url_for_error(url)} timed out after {settings.browser_timeout}s"
    except Exception:
        log_integration_event_sync(
            integration_type="browser",
            name="playwright",
            outcome="failed",
            details={
                **_browser_details(url, action, decision),
                "error": "browser_request_failed",
            },
        )
        logger.exception("Browser automation failed for %s", _safe_url_for_error(url))
        return f"Error: browsing {_safe_url_for_error(url)} failed."


# #1327: browse_webpage consumes the browser seam (seraph.browser.v1); the approval
# and authority wrappers find this hook and admit the call through it.
setattr(browse_webpage, "get_capability_admission", browser_call_admission)
