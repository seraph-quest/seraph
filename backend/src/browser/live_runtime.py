"""Persistent interactive Playwright runtime for ``browser_session`` and ``browser_interact``."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
import logging
from pathlib import Path
import threading
from typing import Any, Awaitable, Callable, Coroutine, Protocol
import uuid

from config.settings import settings
from src.security.site_policy import evaluate_site_access
from src.tools.browser_tool import (
    _blocked_site_message,
    _route_guarded_browser_request,
    _safe_url_for_error,
)
from src.utils.clock import get_clock

logger = logging.getLogger(__name__)

MAX_LIVE_SESSIONS = 4
MAX_LIVE_SESSIONS_PER_OWNER = 2
IDLE_TTL_SECONDS = 600.0
MAX_INTERACTIVE_ELEMENTS = 64
MAX_VALUE_BYTES = 2048
MAX_WAIT_TIMEOUT_MS = 10_000
MAX_SCROLL_AMOUNT = 4000
CLOSE_TIMEOUT_SECONDS = 5.0
CORO_TIMEOUT_MARGIN_SECONDS = 10.0


class LiveBrowserAction(str, Enum):
    CLICK = "click"
    FILL = "fill"
    TYPE = "type"
    SELECT = "select"


class ScrollDirection(str, Enum):
    DOWN = "down"
    UP = "up"
    TOP = "top"
    BOTTOM = "bottom"


class LiveBrowserErrorCode(str, Enum):
    INVALID_URL = "invalid_url"
    SITE_POLICY_BLOCKED = "site_policy_blocked"
    SESSION_LIMIT = "session_limit"
    SESSION_NOT_FOUND = "session_not_found"
    CHROMIUM_UNAVAILABLE = "chromium_unavailable"
    STALE_SNAPSHOT = "stale_snapshot"
    UNKNOWN_REF = "unknown_ref"
    FILE_UPLOAD_BLOCKED = "file_upload_blocked"
    INPUT_TOO_LARGE = "input_too_large"
    UNSUPPORTED_ELEMENT = "unsupported_element"
    INVALID_ARGUMENT = "invalid_argument"
    TIMEOUT = "timeout"
    RUNTIME_FAILED = "runtime_failed"


class LiveBrowserError(RuntimeError):
    """Typed failure raised by ``LiveBrowserRuntime``."""

    def __init__(self, code: LiveBrowserErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class InteractiveElement:
    ref: str
    tag: str
    role: str
    input_type: str
    name: str
    text: str
    href: str
    is_submit: bool
    selector: str

    def as_descriptor(self) -> dict[str, object]:
        return {
            "ref": self.ref,
            "tag": self.tag,
            "role": self.role,
            "input_type": self.input_type,
            "name": self.name,
            "text": self.text,
            "href": self.href,
            "is_submit": self.is_submit,
        }


@dataclass(frozen=True)
class LiveSnapshot:
    url: str
    title: str
    revision: str
    capture: str
    content: str
    elements: tuple[InteractiveElement, ...] = ()
    scroll_y: int = 0


@dataclass(frozen=True)
class LiveActionResult:
    action: LiveBrowserAction
    ref: str
    target_url: str
    is_submit: bool
    snapshot: LiveSnapshot


@dataclass
class _LaunchedPage:
    page: Any
    context: Any | None = None
    browser: Any | None = None
    playwright: Any | None = None
    closers: tuple[Callable[[], Awaitable[None]], ...] = ()


class PageFactory(Protocol):
    async def __call__(self, url: str) -> _LaunchedPage: ...


class DedicatedPageFactory(Protocol):
    async def __call__(
        self,
        profile_dir: Path,
        *,
        executable_path: str | None = None,
    ) -> _LaunchedPage: ...


@dataclass
class _DedicatedSessionEntry:
    owner_tag: str
    session_id: str
    profile_dir: Path
    allowed_origins: tuple[str, ...]
    handle: _LaunchedPage
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class _LiveSessionEntry:
    owner_session_id: str
    session_id: str
    handle: _LaunchedPage
    current_url: str
    snapshot_url: str
    snapshot_revision: str
    ref_map: dict[str, InteractiveElement] = field(default_factory=dict)
    last_used_at: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


# Never emits raw el.value (prevents password/PII echo in snapshots, return strings, and hashes).
# Clears prior data-seraph-ref stamps and stamps every element uniquely to prevent CSS injection
# and duplicate strict-mode collisions.
_INTERACTIVE_SNAPSHOT_JS = """(maxItems) => {
    document.querySelectorAll('[data-seraph-ref]').forEach(n => n.removeAttribute('data-seraph-ref'));
    const selector = 'a[href], button, [role="button"], [role="link"], input, select, textarea';
    const nodes = Array.from(document.querySelectorAll(selector));
    const items = [];
    for (let i = 0; i < nodes.length && items.length < maxItems; i++) {
        const el = nodes[i];
        const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : { width: 1, height: 1 };
        if (rect.width === 0 && rect.height === 0) continue;
        const tag = (el.tagName || '').toLowerCase();
        const inputType = (el.getAttribute && el.getAttribute('type') || '').toLowerCase();
        const role = (el.getAttribute && el.getAttribute('role') || '').toLowerCase() || tag;
        const name = (
            el.getAttribute && (el.getAttribute('aria-label') || el.getAttribute('name') || el.getAttribute('placeholder'))
        ) || '';
        const isFormControl = tag === 'input' || tag === 'textarea' || tag === 'select';
        const text = isFormControl ? '' : (el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 120);
        const href = tag === 'a' ? (el.getAttribute('href') || '') : '';
        const inForm = Boolean(el.closest && el.closest('form'));
        const isSubmit = (
            (tag === 'input' && (inputType === 'submit' || inputType === 'image'))
            || (tag === 'button' && (inputType === 'submit' || (inForm && inputType !== 'button' && inputType !== 'reset')))
        );
        const refId = 'e' + (items.length + 1);
        if (el.setAttribute) {
            el.setAttribute('data-seraph-ref', refId);
        }
        items.push({
            tag,
            role,
            input_type: inputType,
            name: String(name).slice(0, 120),
            text,
            href: String(href).slice(0, 500),
            is_submit: isSubmit,
            selector: '[data-seraph-ref="' + refId + '"]',
        });
    }
    return {
        url: String(window.location.href || ''),
        title: String(document.title || '').slice(0, 200),
        scroll_y: Math.round(window.scrollY || 0),
        elements: items,
    };
}"""

_EXTRACT_TEXT_JS = """() => {
    const scripts = document.querySelectorAll('script, style, nav, footer, header');
    scripts.forEach(el => el.remove());
    return document.body ? document.body.innerText : '';
}"""


def _check_url_allowed(url: str) -> None:
    cleaned = url.strip()
    if not cleaned.startswith(("http://", "https://")):
        raise LiveBrowserError(
            LiveBrowserErrorCode.INVALID_URL,
            "Error: URL must start with http:// or https://",
        )
    decision = evaluate_site_access(cleaned, resolve_dns=True)
    if not decision.allowed:
        raise LiveBrowserError(
            LiveBrowserErrorCode.SITE_POLICY_BLOCKED,
            _blocked_site_message(decision),
        )


def _check_href_allowed(href: str, base_url: str) -> None:
    raw = href.strip()
    if not raw:
        return
    lower = raw.lower()
    if lower.startswith(("http://", "https://")):
        _check_url_allowed(raw)
        return
    if raw.startswith("//"):
        scheme = "https:" if base_url.lower().startswith("https://") else "http:"
        _check_url_allowed(f"{scheme}{raw}")


def _compute_revision(url: str, elements: tuple[InteractiveElement, ...]) -> str:
    payload = [url, [el.as_descriptor() for el in elements]]
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def _safe_href_display(href: str) -> str:
    stripped = href.strip()
    if not stripped:
        return ""
    lower = stripped.lower()
    if lower.startswith(("http://", "https://")):
        return _safe_url_for_error(stripped)
    if stripped.startswith("//"):
        return _safe_url_for_error(f"https:{stripped}")
    return stripped


def _format_interactive_content(
    *,
    url: str,
    title: str,
    revision: str,
    scroll_y: int,
    elements: tuple[InteractiveElement, ...],
) -> str:
    safe_url = _safe_url_for_error(url)
    lines = [
        f"URL: {safe_url}",
        f"Title: {title or '(untitled)'}",
        f"Revision: {revision}",
        f"Scroll Y: {scroll_y}",
        f"Interactive elements ({len(elements)}):",
    ]
    for el in elements:
        submit_tag = " [submit]" if el.is_submit else ""
        type_tag = f" type={el.input_type}" if el.input_type else ""
        safe_href = _safe_href_display(el.href)
        label = el.text or el.name or safe_href or "(unlabeled)"
        href_tag = f" -> {safe_href}" if safe_href and el.href.strip().lower().startswith(("http://", "https://", "//")) else ""
        lines.append(f"- [{el.ref}] <{el.tag}{type_tag}> role={el.role}{submit_tag}: {label}{href_tag}")
    if not elements:
        lines.append("- (no visible interactive elements)")
    return "\n".join(lines)


def _validate_value_bytes(value: str) -> None:
    encoded_len = len(value.encode("utf-8"))
    if encoded_len > MAX_VALUE_BYTES:
        raise LiveBrowserError(
            LiveBrowserErrorCode.INPUT_TOO_LARGE,
            f"Error: Input value exceeds maximum of {MAX_VALUE_BYTES} UTF-8 bytes.",
        )


def _translate_exception(exc: Exception, *, operation: str, timeout_seconds: int) -> LiveBrowserError:
    if isinstance(exc, LiveBrowserError):
        return exc
    if isinstance(exc, TimeoutError) or type(exc).__name__ == "TimeoutError":
        return LiveBrowserError(
            LiveBrowserErrorCode.TIMEOUT,
            f"Error: Browser {operation} timed out after {timeout_seconds}s.",
        )
    logger.warning("Interactive browser %s failed (%s)", operation, type(exc).__name__)
    return LiveBrowserError(
        LiveBrowserErrorCode.RUNTIME_FAILED,
        f"Error: Interactive browser {operation} failed.",
    )


async def _default_playwright_page_factory(url: str) -> _LaunchedPage:
    del url  # Navigation happens after context route/popup/download guards are installed.
    try:
        from playwright.async_api import async_playwright
    except Exception as exc:  # pragma: no cover - playwright missing
        raise LiveBrowserError(
            LiveBrowserErrorCode.CHROMIUM_UNAVAILABLE,
            "Error: Playwright is not available in this runtime.",
        ) from exc

    playwright = await async_playwright().start()
    browser = None
    context = None
    page = None
    try:
        # Keep Chromium renderer sandbox enabled by default for JS-enabled untrusted pages.
        browser = await playwright.chromium.launch(headless=True, chromium_sandbox=True)
        context = await browser.new_context(
            accept_downloads=False,
            service_workers="block",
            permissions=[],
            storage_state=None,
            http_credentials=None,
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        )
        page = await context.new_page()
        return _LaunchedPage(page=page, context=context, browser=browser, playwright=playwright)
    except BaseException as exc:
        for obj, method in ((page, "close"), (context, "close"), (browser, "close"), (playwright, "stop")):
            if obj is not None:
                try:
                    await asyncio.wait_for(getattr(obj, method)(), timeout=CLOSE_TIMEOUT_SECONDS)
                except Exception:
                    pass
        if isinstance(exc, asyncio.CancelledError):
            raise
        msg = str(exc)
        if "Executable doesn't exist" in msg or "playwright install" in msg.lower():
            raise LiveBrowserError(
                LiveBrowserErrorCode.CHROMIUM_UNAVAILABLE,
                "Error: Chromium browser executable is not installed. Run `uv run playwright install chromium`.",
            ) from exc
        raise LiveBrowserError(
            LiveBrowserErrorCode.RUNTIME_FAILED,
            "Error: Failed to launch interactive Chromium browser.",
        ) from exc


async def _launch_dedicated_persistent_page(
    profile_dir: Path,
    *,
    executable_path: str | None = None,
) -> _LaunchedPage:
    """Launch a persistent Chromium context bound strictly to ``profile_dir``.

    Never imports cookies or storage from the operator's main browser profile.
    """
    try:
        from playwright.async_api import async_playwright
    except Exception as exc:  # pragma: no cover - playwright missing
        raise LiveBrowserError(
            LiveBrowserErrorCode.CHROMIUM_UNAVAILABLE,
            "Error: Playwright is not available in this runtime.",
        ) from exc

    playwright = await async_playwright().start()
    context = None
    page = None
    try:
        launch_kwargs: dict[str, Any] = {
            "user_data_dir": str(profile_dir),
            "headless": True,
            "chromium_sandbox": True,
            "accept_downloads": False,
            "service_workers": "block",
            "permissions": [],
        }
        if executable_path:
            launch_kwargs["executable_path"] = executable_path
        context = await playwright.chromium.launch_persistent_context(**launch_kwargs)
        existing_pages = getattr(context, "pages", None)
        if isinstance(existing_pages, list) and existing_pages:
            page = existing_pages[0]
        else:
            page = await context.new_page()
        return _LaunchedPage(page=page, context=context, browser=None, playwright=playwright)
    except BaseException as exc:
        for obj, method in ((page, "close"), (context, "close"), (playwright, "stop")):
            if obj is not None and hasattr(obj, method):
                try:
                    await asyncio.wait_for(getattr(obj, method)(), timeout=CLOSE_TIMEOUT_SECONDS)
                except Exception:
                    pass
        if isinstance(exc, asyncio.CancelledError):
            raise
        msg = str(exc)
        if "Executable doesn't exist" in msg or "playwright install" in msg.lower():
            raise LiveBrowserError(
                LiveBrowserErrorCode.CHROMIUM_UNAVAILABLE,
                "Error: Chromium browser executable is not installed. Run `uv run playwright install chromium`.",
            ) from exc
        raise LiveBrowserError(
            LiveBrowserErrorCode.RUNTIME_FAILED,
            "Error: Failed to launch dedicated persistent Chromium browser.",
        ) from exc


class LiveBrowserRuntime:
    """In-memory owner of persistent interactive Playwright pages."""

    def __init__(
        self,
        *,
        page_factory: PageFactory | None = None,
        dedicated_page_factory: DedicatedPageFactory | None = None,
        max_sessions: int = MAX_LIVE_SESSIONS,
        max_sessions_per_owner: int = MAX_LIVE_SESSIONS_PER_OWNER,
        idle_ttl_seconds: float = IDLE_TTL_SECONDS,
    ) -> None:
        self._page_factory: PageFactory = page_factory or _default_playwright_page_factory
        self._dedicated_page_factory: DedicatedPageFactory = (
            dedicated_page_factory or _launch_dedicated_persistent_page
        )
        self._max_sessions = max_sessions
        self._max_sessions_per_owner = max_sessions_per_owner
        self._idle_ttl_seconds = idle_ttl_seconds
        self._thread_lock = threading.Lock()
        self._shutdown_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._generation: int = 0
        self._sessions: dict[tuple[str, str], _LiveSessionEntry] = {}
        self._dedicated_sessions: dict[str, _DedicatedSessionEntry] = {}
        self._reserved_slots: dict[tuple[str, str], str] = {}
        self._dedicated_reserved_slots: dict[str, str] = {}
        self._bg_tasks: set[asyncio.Task[object]] = set()

    def set_page_factory_for_tests(self, factory: PageFactory | None) -> None:
        self.close_all()
        self._page_factory = factory or _default_playwright_page_factory

    def set_dedicated_page_factory_for_tests(self, factory: DedicatedPageFactory | None) -> None:
        self.close_all()
        self._dedicated_page_factory = factory or _launch_dedicated_persistent_page

    def has_session(self, *, owner_session_id: str, session_id: str) -> bool:
        with self._thread_lock:
            return (owner_session_id, session_id) in self._sessions

    def has_dedicated_session(self, session_id: str) -> bool:
        with self._thread_lock:
            return session_id in self._dedicated_sessions

    def peek_element(
        self,
        *,
        owner_session_id: str,
        session_id: str,
        ref: str,
    ) -> tuple[str, InteractiveElement] | None:
        """Read-only lookup of current URL and interactive element for approval binding."""
        with self._thread_lock:
            entry = self._sessions.get((owner_session_id, session_id))
            if entry is None:
                return None
            url = entry.current_url or entry.snapshot_url
            element = entry.ref_map.get(ref.strip())
            if element is None:
                return None
            return (url, element)

    def _ensure_loop_locked(self) -> tuple[asyncio.AbstractEventLoop, int]:
        if self._loop is not None and self._thread is not None and self._thread.is_alive():
            return self._loop, self._generation
        ready = threading.Event()
        holder: dict[str, asyncio.AbstractEventLoop] = {}

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            holder["loop"] = loop
            ready.set()
            try:
                loop.run_forever()
            finally:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.close()

        thread = threading.Thread(target=_runner, name="seraph-live-browser", daemon=True)
        thread.start()
        ready.wait(timeout=5.0)
        loop = holder.get("loop")
        if loop is None:
            raise LiveBrowserError(
                LiveBrowserErrorCode.RUNTIME_FAILED,
                "Error: Failed to initialize interactive browser event loop.",
            )
        self._loop = loop
        self._thread = thread
        return loop, self._generation

    def _run_coro(
        self,
        coro: Coroutine[Any, Any, Any],
        *,
        operation: str,
        timeout: float | None = None,
        spawn_loop: bool = True,
    ) -> Any:
        with self._shutdown_lock:
            with self._thread_lock:
                if not spawn_loop and (self._loop is None or self._thread is None or not self._thread.is_alive()):
                    coro.close()
                    raise LiveBrowserError(
                        LiveBrowserErrorCode.SESSION_NOT_FOUND,
                        "Error: Interactive browser runtime is not running.",
                    )
                loop, _gen = self._ensure_loop_locked()
            effective_timeout = (
                timeout
                if timeout is not None
                else float(settings.browser_timeout) + CORO_TIMEOUT_MARGIN_SECONDS
            )
            future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return future.result(timeout=effective_timeout)
        except TimeoutError as exc:
            future.cancel()
            raise LiveBrowserError(
                LiveBrowserErrorCode.TIMEOUT,
                f"Error: Browser {operation} timed out after {int(effective_timeout)}s.",
            ) from exc
        except Exception as exc:
            raise _translate_exception(exc, operation=operation, timeout_seconds=int(effective_timeout)) from exc

    def _track_bg_task(self, coro: Coroutine[Any, Any, object]) -> None:
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return
        task = running_loop.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _install_guards(self, handle: _LaunchedPage) -> None:
        page = handle.page
        context = handle.context

        def _on_popup(popup: Any) -> None:
            if popup is page:
                return

            async def _close_popup() -> None:
                try:
                    await asyncio.wait_for(popup.close(), timeout=CLOSE_TIMEOUT_SECONDS)
                except Exception:
                    pass

            self._track_bg_task(_close_popup())

        def _on_download(download: Any) -> None:
            async def _cancel_download() -> None:
                try:
                    await asyncio.wait_for(download.cancel(), timeout=CLOSE_TIMEOUT_SECONDS)
                except Exception:
                    pass

            self._track_bg_task(_cancel_download())

        def _on_filechooser(_chooser: Any) -> None:
            logger.warning("Blocked unexpected file chooser on interactive browser session")

        if context is not None and hasattr(context, "on"):
            context.on("page", _on_popup)
        if hasattr(page, "on"):
            page.on("download", _on_download)
            page.on("filechooser", _on_filechooser)

    async def _close_handle(self, handle: _LaunchedPage) -> None:
        for obj, method in (
            (handle.page, "close"),
            (handle.context, "close"),
            (handle.browser, "close"),
            (handle.playwright, "stop"),
        ):
            if obj is not None and hasattr(obj, method):
                try:
                    await asyncio.wait_for(getattr(obj, method)(), timeout=CLOSE_TIMEOUT_SECONDS)
                except Exception:
                    logger.warning("Failed closing browser resource via %s", method, exc_info=True)
        for closer in handle.closers:
            try:
                await asyncio.wait_for(closer(), timeout=CLOSE_TIMEOUT_SECONDS)
            except Exception:
                logger.warning("Failed closing custom browser resource", exc_info=True)

    @staticmethod
    def _is_benign_already_closed_error(exc: Exception) -> bool:
        message = str(exc).lower()
        return any(
            marker in message
            for marker in (
                "target page, context or browser has been closed",
                "target closed",
                "browser has been closed",
                "context has been closed",
                "page has been closed",
                "already closed",
            )
        )

    async def _close_handle_strict(self, handle: _LaunchedPage) -> None:
        """Close every resource on ``handle``, propagating unexpected failures."""
        first_error: Exception | None = None
        for obj, method in (
            (handle.page, "close"),
            (handle.context, "close"),
            (handle.browser, "close"),
            (handle.playwright, "stop"),
        ):
            if obj is not None and hasattr(obj, method):
                try:
                    await asyncio.wait_for(getattr(obj, method)(), timeout=CLOSE_TIMEOUT_SECONDS)
                except Exception as exc:
                    if self._is_benign_already_closed_error(exc):
                        continue
                    logger.warning("Failed closing dedicated browser resource via %s", method, exc_info=True)
                    if first_error is None:
                        first_error = exc
        for closer in handle.closers:
            try:
                await asyncio.wait_for(closer(), timeout=CLOSE_TIMEOUT_SECONDS)
            except Exception as exc:
                if self._is_benign_already_closed_error(exc):
                    continue
                logger.warning("Failed closing custom dedicated browser resource", exc_info=True)
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    async def _drain_bg_tasks(self) -> None:
        if not self._bg_tasks:
            return
        pending = list(self._bg_tasks)
        await asyncio.gather(*pending, return_exceptions=True)

    async def _evict_expired_async(self) -> None:
        now = get_clock().monotonic()
        expired_entries: list[_LiveSessionEntry] = []
        with self._thread_lock:
            for key, entry in list(self._sessions.items()):
                if entry.lock.locked():
                    continue
                if (now - entry.last_used_at) > self._idle_ttl_seconds:
                    expired_entries.append(self._sessions.pop(key))
        for entry in expired_entries:
            async with entry.lock:
                await self._close_handle(entry.handle)

    def _invalidate_snapshot(self, entry: _LiveSessionEntry) -> None:
        entry.snapshot_url = ""
        entry.snapshot_revision = ""
        entry.ref_map = {}

    async def _capture_snapshot_async(self, entry: _LiveSessionEntry, capture: str) -> LiveSnapshot:
        page = entry.handle.page
        current_url = str(getattr(page, "url", "") or entry.current_url)
        _check_url_allowed(current_url)
        entry.current_url = current_url
        entry.last_used_at = get_clock().monotonic()

        if capture == "screenshot":
            raw = await page.screenshot(type="png")
            encoded = base64.b64encode(raw).decode("utf-8")
            content = f"Screenshot captured ({len(raw)} bytes). Base64 data: {encoded}"
            return LiveSnapshot(
                url=current_url,
                title="",
                revision=entry.snapshot_revision,
                capture="screenshot",
                content=content,
            )

        if capture == "html":
            html = str(await page.content())
            if len(html) > 50_000:
                html = html[:50_000] + "\n... (truncated)"
            return LiveSnapshot(
                url=current_url,
                title="",
                revision=entry.snapshot_revision,
                capture="html",
                content=html,
            )

        if capture == "extract":
            text = str(await page.evaluate(_EXTRACT_TEXT_JS))
            if len(text) > 20_000:
                text = text[:20_000] + "\n... (truncated)"
            return LiveSnapshot(
                url=current_url,
                title="",
                revision=entry.snapshot_revision,
                capture="extract",
                content=text if text.strip() else "(page had no readable text content)",
            )

        raw_state = await page.evaluate(_INTERACTIVE_SNAPSHOT_JS, MAX_INTERACTIVE_ELEMENTS)
        if not isinstance(raw_state, dict):
            raw_state = {}
        raw_elements = raw_state.get("elements")
        elements_list: list[InteractiveElement] = []
        ref_map: dict[str, InteractiveElement] = {}
        if isinstance(raw_elements, list):
            for idx, item in enumerate(raw_elements[:MAX_INTERACTIVE_ELEMENTS], start=1):
                if not isinstance(item, dict):
                    continue
                ref = f"e{idx}"
                element = InteractiveElement(
                    ref=ref,
                    tag=str(item.get("tag") or "").lower(),
                    role=str(item.get("role") or "").lower(),
                    input_type=str(item.get("input_type") or "").lower(),
                    name=str(item.get("name") or "")[:120],
                    text=str(item.get("text") or "")[:120],
                    href=str(item.get("href") or "")[:500],
                    is_submit=bool(item.get("is_submit")),
                    selector=str(item.get("selector") or ""),
                )
                elements_list.append(element)
                ref_map[ref] = element

        elements = tuple(elements_list)
        snap_url = str(raw_state.get("url") or current_url)
        _check_url_allowed(snap_url)
        title = str(raw_state.get("title") or "")[:200]
        scroll_y = int(raw_state.get("scroll_y") or 0)
        revision = _compute_revision(snap_url, elements)
        entry.current_url = snap_url
        entry.snapshot_url = snap_url
        entry.snapshot_revision = revision
        entry.ref_map = ref_map
        content = _format_interactive_content(
            url=snap_url,
            title=title,
            revision=revision,
            scroll_y=scroll_y,
            elements=elements,
        )
        return LiveSnapshot(
            url=snap_url,
            title=title,
            revision=revision,
            capture="interactive",
            content=content,
            elements=elements,
            scroll_y=scroll_y,
        )

    def _get_entry(self, owner_session_id: str, session_id: str) -> _LiveSessionEntry:
        with self._thread_lock:
            entry = self._sessions.get((owner_session_id, session_id))
        if entry is None:
            raise LiveBrowserError(
                LiveBrowserErrorCode.SESSION_NOT_FOUND,
                f"Error: No live interactive browser session found for '{session_id}'.",
            )
        return entry

    def _require_element_for_revision(
        self,
        entry: _LiveSessionEntry,
        *,
        ref: str,
        expected_revision: str,
    ) -> InteractiveElement:
        current_url = str(getattr(entry.handle.page, "url", "") or entry.current_url)
        if (
            not expected_revision.strip()
            or expected_revision.strip() != entry.snapshot_revision
            or (entry.snapshot_url and current_url != entry.snapshot_url)
        ):
            raise LiveBrowserError(
                LiveBrowserErrorCode.STALE_SNAPSHOT,
                "Error: Stale browser snapshot revision; capture a fresh interactive snapshot first.",
            )
        element = entry.ref_map.get(ref.strip())
        if element is None:
            raise LiveBrowserError(
                LiveBrowserErrorCode.UNKNOWN_REF,
                f"Error: Unknown interactive element ref '{ref.strip()}'.",
            )
        return element

    async def _park_on_blank_best_effort(self, page: Any) -> None:
        if hasattr(page, "goto"):
            try:
                await asyncio.wait_for(page.goto("about:blank"), timeout=CLOSE_TIMEOUT_SECONDS)
            except Exception:
                pass

    async def _goto_guarded(self, page: Any, url: str) -> str:
        _check_url_allowed(url)
        response = await page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=int(settings.browser_timeout * 1000),
        )
        final_url = str(getattr(response, "url", None) or getattr(page, "url", None) or url)
        _check_url_allowed(final_url)
        return final_url

    def open_session(
        self,
        *,
        owner_session_id: str,
        session_id: str,
        url: str,
        capture: str = "interactive",
    ) -> LiveSnapshot:
        _check_url_allowed(url)
        key = (owner_session_id, session_id)

        async def _op() -> LiveSnapshot:
            await self._evict_expired_async()
            with self._thread_lock:
                total = len(self._sessions) + len(self._reserved_slots)
                owner_count = sum(1 for (owner, _sid) in self._sessions if owner == owner_session_id)
                owner_count += sum(1 for owner in self._reserved_slots.values() if owner == owner_session_id)
                if total >= self._max_sessions:
                    raise LiveBrowserError(
                        LiveBrowserErrorCode.SESSION_LIMIT,
                        f"Error: Maximum live browser sessions ({self._max_sessions}) reached; close one first.",
                    )
                if owner_count >= self._max_sessions_per_owner:
                    raise LiveBrowserError(
                        LiveBrowserErrorCode.SESSION_LIMIT,
                        f"Error: Maximum live browser sessions per operator ({self._max_sessions_per_owner}) reached.",
                    )
                self._reserved_slots[key] = owner_session_id
                gen = self._generation

            handle: _LaunchedPage | None = None
            inserted = False
            try:
                handle = await self._page_factory(url)
                self._install_guards(handle)
                # Install route guard on context (covers popups/new tabs before they close).
                if handle.context is not None and hasattr(handle.context, "route"):
                    await handle.context.route("**/*", _route_guarded_browser_request)
                elif hasattr(handle.page, "route"):
                    await handle.page.route("**/*", _route_guarded_browser_request)
                final_url = await self._goto_guarded(handle.page, url)
                entry = _LiveSessionEntry(
                    owner_session_id=owner_session_id,
                    session_id=session_id,
                    handle=handle,
                    current_url=final_url,
                    snapshot_url="",
                    snapshot_revision="",
                    last_used_at=get_clock().monotonic(),
                )
                snapshot = await self._capture_snapshot_async(entry, capture)
                with self._thread_lock:
                    if self._generation != gen:
                        raise LiveBrowserError(
                            LiveBrowserErrorCode.RUNTIME_FAILED,
                            "Error: Browser runtime shut down while opening session.",
                        )
                    self._sessions[key] = entry
                    inserted = True
                return snapshot
            except BaseException:
                if handle is not None and not inserted:
                    await self._close_handle(handle)
                    await self._drain_bg_tasks()
                raise
            finally:
                with self._thread_lock:
                    self._reserved_slots.pop(key, None)

        return self._run_coro(_op(), operation="open")

    def navigate(
        self,
        *,
        owner_session_id: str,
        session_id: str,
        url: str,
        capture: str = "interactive",
    ) -> LiveSnapshot:
        _check_url_allowed(url)
        entry = self._get_entry(owner_session_id, session_id)

        async def _op() -> LiveSnapshot:
            async with entry.lock:
                entry.last_used_at = get_clock().monotonic()
                try:
                    final_url = await self._goto_guarded(entry.handle.page, url)
                except LiveBrowserError as exc:
                    self._invalidate_snapshot(entry)
                    if exc.code == LiveBrowserErrorCode.SITE_POLICY_BLOCKED:
                        await self._park_on_blank_best_effort(entry.handle.page)
                    raise
                entry.current_url = final_url
                self._invalidate_snapshot(entry)
                return await self._capture_snapshot_async(entry, capture)

        return self._run_coro(_op(), operation="navigate")

    def snapshot(
        self,
        *,
        owner_session_id: str,
        session_id: str,
        capture: str = "interactive",
    ) -> LiveSnapshot:
        entry = self._get_entry(owner_session_id, session_id)

        async def _op() -> LiveSnapshot:
            async with entry.lock:
                entry.last_used_at = get_clock().monotonic()
                return await self._capture_snapshot_async(entry, capture)

        return self._run_coro(_op(), operation="snapshot")

    def wait(
        self,
        *,
        owner_session_id: str,
        session_id: str,
        ref: str = "",
        timeout_ms: int = 1000,
    ) -> LiveSnapshot:
        if timeout_ms < 1 or timeout_ms > MAX_WAIT_TIMEOUT_MS:
            raise LiveBrowserError(
                LiveBrowserErrorCode.INVALID_ARGUMENT,
                f"Error: wait timeout_ms must be between 1 and {MAX_WAIT_TIMEOUT_MS}.",
            )
        entry = self._get_entry(owner_session_id, session_id)

        async def _op() -> LiveSnapshot:
            async with entry.lock:
                entry.last_used_at = get_clock().monotonic()
                page = entry.handle.page
                if ref.strip():
                    element = entry.ref_map.get(ref.strip())
                    if element is None:
                        raise LiveBrowserError(
                            LiveBrowserErrorCode.UNKNOWN_REF,
                            f"Error: Unknown interactive element ref '{ref.strip()}'.",
                        )
                    await page.locator(element.selector).wait_for(state="visible", timeout=timeout_ms)
                else:
                    await page.wait_for_timeout(timeout_ms)
                return await self._capture_snapshot_async(entry, "interactive")

        return self._run_coro(_op(), operation="wait")

    def scroll(
        self,
        *,
        owner_session_id: str,
        session_id: str,
        direction: str = "down",
        amount: int = 600,
        ref: str = "",
    ) -> LiveSnapshot:
        try:
            scroll_dir = ScrollDirection(direction.strip().lower())
        except ValueError as exc:
            raise LiveBrowserError(
                LiveBrowserErrorCode.INVALID_ARGUMENT,
                "Error: scroll direction must be down, up, top, or bottom.",
            ) from exc
        if amount < 1 or amount > MAX_SCROLL_AMOUNT:
            raise LiveBrowserError(
                LiveBrowserErrorCode.INVALID_ARGUMENT,
                f"Error: scroll amount must be between 1 and {MAX_SCROLL_AMOUNT}.",
            )
        entry = self._get_entry(owner_session_id, session_id)

        async def _op() -> LiveSnapshot:
            async with entry.lock:
                entry.last_used_at = get_clock().monotonic()
                page = entry.handle.page
                if ref.strip():
                    element = entry.ref_map.get(ref.strip())
                    if element is None:
                        raise LiveBrowserError(
                            LiveBrowserErrorCode.UNKNOWN_REF,
                            f"Error: Unknown interactive element ref '{ref.strip()}'.",
                        )
                    await page.locator(element.selector).scroll_into_view_if_needed(
                        timeout=int(settings.browser_timeout * 1000)
                    )
                elif scroll_dir == ScrollDirection.DOWN:
                    await page.evaluate("(dy) => window.scrollBy(0, dy)", amount)
                elif scroll_dir == ScrollDirection.UP:
                    await page.evaluate("(dy) => window.scrollBy(0, -dy)", amount)
                elif scroll_dir == ScrollDirection.TOP:
                    await page.evaluate("() => window.scrollTo(0, 0)")
                else:
                    await page.evaluate("() => window.scrollTo(0, document.body.scrollHeight || 0)")
                return await self._capture_snapshot_async(entry, "interactive")

        return self._run_coro(_op(), operation="scroll")

    def interact(
        self,
        *,
        owner_session_id: str,
        session_id: str,
        action: LiveBrowserAction,
        ref: str,
        expected_revision: str,
        value: str = "",
        submit: bool = False,
    ) -> LiveActionResult:
        entry = self._get_entry(owner_session_id, session_id)

        async def _op() -> LiveActionResult:
            async with entry.lock:
                entry.last_used_at = get_clock().monotonic()
                element = self._require_element_for_revision(
                    entry,
                    ref=ref,
                    expected_revision=expected_revision,
                )
                page = entry.handle.page
                timeout_ms = int(settings.browser_timeout * 1000)
                locator = page.locator(element.selector)

                if action == LiveBrowserAction.CLICK:
                    if element.tag == "input" and element.input_type == "file":
                        raise LiveBrowserError(
                            LiveBrowserErrorCode.FILE_UPLOAD_BLOCKED,
                            "Error: File uploads via input[type=file] are blocked.",
                        )
                    _check_href_allowed(element.href, entry.current_url)
                    await locator.click(timeout=timeout_ms)
                elif action == LiveBrowserAction.FILL:
                    if element.tag == "input" and element.input_type == "file":
                        raise LiveBrowserError(
                            LiveBrowserErrorCode.FILE_UPLOAD_BLOCKED,
                            "Error: File uploads via input[type=file] are blocked.",
                        )
                    _validate_value_bytes(value)
                    await locator.fill(value, timeout=timeout_ms)
                elif action == LiveBrowserAction.TYPE:
                    if element.tag == "input" and element.input_type == "file":
                        raise LiveBrowserError(
                            LiveBrowserErrorCode.FILE_UPLOAD_BLOCKED,
                            "Error: File uploads via input[type=file] are blocked.",
                        )
                    _validate_value_bytes(value)
                    await locator.press_sequentially(value, timeout=timeout_ms)
                    if submit:
                        await locator.press("Enter", timeout=timeout_ms)
                elif action == LiveBrowserAction.SELECT:
                    if element.tag != "select":
                        raise LiveBrowserError(
                            LiveBrowserErrorCode.UNSUPPORTED_ELEMENT,
                            f"Error: select requires a <select> element, got <{element.tag}>.",
                        )
                    _validate_value_bytes(value)
                    await locator.select_option(value=value, timeout=timeout_ms)

                post_url = str(getattr(page, "url", "") or entry.current_url)
                self._invalidate_snapshot(entry)
                try:
                    _check_url_allowed(post_url)
                except LiveBrowserError as exc:
                    if exc.code == LiveBrowserErrorCode.SITE_POLICY_BLOCKED:
                        await self._park_on_blank_best_effort(page)
                    raise
                entry.current_url = post_url
                snapshot = await self._capture_snapshot_async(entry, "interactive")
                return LiveActionResult(
                    action=action,
                    ref=element.ref,
                    target_url=post_url,
                    is_submit=bool(element.is_submit or (action == LiveBrowserAction.TYPE and submit)),
                    snapshot=snapshot,
                )

        return self._run_coro(_op(), operation=action.value)

    def close_session(self, *, owner_session_id: str, session_id: str) -> bool:
        with self._thread_lock:
            entry = self._sessions.pop((owner_session_id, session_id), None)
        if entry is None:
            return False

        async def _op() -> None:
            async with entry.lock:
                await self._close_handle(entry.handle)
            await self._drain_bg_tasks()

        try:
            self._run_coro(_op(), operation="close", timeout=CLOSE_TIMEOUT_SECONDS * 4, spawn_loop=False)
        except LiveBrowserError as exc:
            if exc.code != LiveBrowserErrorCode.SESSION_NOT_FOUND:
                raise
        return True

    def open_dedicated_session(
        self,
        owner_tag: str,
        profile_dir: Path,
        allowed_origins: tuple[str, ...],
    ) -> str:
        """Open a persistent dedicated Chrome session enforcing ``allowed_origins``."""
        if not str(owner_tag or "").strip():
            raise LiveBrowserError(
                LiveBrowserErrorCode.INVALID_ARGUMENT,
                "Error: Dedicated browser session requires a non-empty owner_tag.",
            )
        if profile_dir.is_symlink():
            raise LiveBrowserError(
                LiveBrowserErrorCode.INVALID_ARGUMENT,
                "Error: Dedicated browser profile directory must not be a symlink.",
            )
        origins = tuple(allowed_origins)
        session_id = f"ded-sess-{uuid.uuid4().hex[:16]}"

        async def _op() -> str:
            with self._thread_lock:
                total = len(self._dedicated_sessions) + len(self._dedicated_reserved_slots)
                owner_count = sum(
                    1 for entry in self._dedicated_sessions.values() if entry.owner_tag == owner_tag
                )
                owner_count += sum(
                    1 for reserved_owner in self._dedicated_reserved_slots.values() if reserved_owner == owner_tag
                )
                if total >= self._max_sessions:
                    raise LiveBrowserError(
                        LiveBrowserErrorCode.SESSION_LIMIT,
                        f"Error: Maximum dedicated browser sessions ({self._max_sessions}) reached; close one first.",
                    )
                if owner_count >= self._max_sessions_per_owner:
                    raise LiveBrowserError(
                        LiveBrowserErrorCode.SESSION_LIMIT,
                        f"Error: Maximum dedicated browser sessions per operator ({self._max_sessions_per_owner}) reached.",
                    )
                self._dedicated_reserved_slots[session_id] = owner_tag
                gen = self._generation
            handle: _LaunchedPage | None = None
            inserted = False
            try:
                handle = await self._dedicated_page_factory(profile_dir)
                self._install_guards(handle)

                async def _guarded_route(route: Any, request: Any) -> None:
                    await _route_guarded_browser_request(
                        route,
                        request,
                        allowed_origins=origins,
                    )

                if handle.context is not None and hasattr(handle.context, "route"):
                    await handle.context.route("**/*", _guarded_route)
                elif hasattr(handle.page, "route"):
                    await handle.page.route("**/*", _guarded_route)

                entry = _DedicatedSessionEntry(
                    owner_tag=owner_tag,
                    session_id=session_id,
                    profile_dir=profile_dir,
                    allowed_origins=origins,
                    handle=handle,
                )
                with self._thread_lock:
                    if self._generation != gen:
                        raise LiveBrowserError(
                            LiveBrowserErrorCode.RUNTIME_FAILED,
                            "Error: Browser runtime shut down while opening dedicated session.",
                        )
                    self._dedicated_sessions[session_id] = entry
                    inserted = True
                return session_id
            except BaseException:
                if handle is not None and not inserted:
                    await self._close_handle(handle)
                    await self._drain_bg_tasks()
                raise
            finally:
                with self._thread_lock:
                    self._dedicated_reserved_slots.pop(session_id, None)

        return self._run_coro(_op(), operation="open_dedicated")

    def close_dedicated_session(self, session_id: str) -> None:
        """Close a persistent dedicated session; propagates close failures.

        Keeps the entry registered on close failure so a subsequent kill-switch
        or revoke retry attempts teardown against the same live handle.
        """
        with self._thread_lock:
            entry = self._dedicated_sessions.get(session_id)
        if entry is None:
            return None

        async def _op() -> None:
            async with entry.lock:
                await self._close_handle_strict(entry.handle)
            await self._drain_bg_tasks()

        try:
            self._run_coro(
                _op(),
                operation="close_dedicated",
                timeout=CLOSE_TIMEOUT_SECONDS * 4,
                spawn_loop=False,
            )
        except LiveBrowserError as exc:
            if exc.code == LiveBrowserErrorCode.SESSION_NOT_FOUND:
                with self._thread_lock:
                    self._dedicated_sessions.pop(session_id, None)
                return None
            raise
        with self._thread_lock:
            self._dedicated_sessions.pop(session_id, None)
        return None

    def close_all(self) -> None:
        with self._shutdown_lock:
            with self._thread_lock:
                self._generation += 1
                self._reserved_slots.clear()
                self._dedicated_reserved_slots.clear()
                entries = list(self._sessions.values())
                self._sessions.clear()
                dedicated_entries = list(self._dedicated_sessions.values())
                self._dedicated_sessions.clear()
                loop = self._loop
                thread = self._thread
                self._loop = None
                self._thread = None

            if loop is None:
                return

            async def _shutdown() -> None:
                for entry in entries:
                    try:
                        await self._close_handle(entry.handle)
                    except Exception:
                        logger.warning("Failed closing live browser session during shutdown", exc_info=True)
                for ded_entry in dedicated_entries:
                    try:
                        await self._close_handle(ded_entry.handle)
                    except Exception:
                        logger.warning("Failed closing dedicated browser session during shutdown", exc_info=True)
                await self._drain_bg_tasks()

            try:
                future = asyncio.run_coroutine_threadsafe(_shutdown(), loop)
                future.result(timeout=CLOSE_TIMEOUT_SECONDS * max(2, len(entries) + len(dedicated_entries) + 1))
            except Exception:
                logger.warning("Timed out waiting for live browser shutdown", exc_info=True)
            finally:
                try:
                    loop.call_soon_threadsafe(loop.stop)
                except RuntimeError:
                    pass
                if thread is not None and thread is not threading.current_thread():
                    thread.join(timeout=CLOSE_TIMEOUT_SECONDS)


live_browser_runtime = LiveBrowserRuntime()


def reset_live_browser_runtime() -> None:
    """Close all live sessions and restore default Playwright factories for test isolation."""
    live_browser_runtime.set_page_factory_for_tests(None)
    live_browser_runtime.set_dedicated_page_factory_for_tests(None)
