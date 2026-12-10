import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { NewTaskMenu, parseTaskTypes, UNSUPPORTED_TASK_TYPE_REASON } from "./NewTaskMenu";
import type { TaskTypeItem } from "./NewTaskMenu";

function response(payload: unknown, ok = true, status = ok ? 200 : 500) {
  return { ok, status, json: async () => payload };
}

// What the server answers in these tests. The menu must draw exactly this,
// whatever it holds, so it is deliberately not the real list.
const SERVER_TYPES: TaskTypeItem[] = [
  { id: "alpha", label: "Water the plants", description: "Plants get water.", capability_id: "garden.water.v1", available: true, unavailable_reason: null },
  { id: "beta", label: "Feed the cat", description: "The cat gets fed.", capability_id: null, available: false, unavailable_reason: "Needs a model in Settings → Model." },
  { id: "gamma", label: "Sweep the floor", description: "The floor gets swept.", capability_id: "home.sweep.v1", available: true, unavailable_reason: null },
  { id: "delta", label: "Paint the fence", description: "A kind this cockpit has no form for.", capability_id: "home.paint.v1", available: true, unavailable_reason: null },
];
const SUPPORTED = new Set(["alpha", "beta", "gamma"]);

describe("NewTaskMenu", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    fetchMock.mockReset();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function serve(payload: unknown, ok = true) {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      expect(String(input)).toMatch(/\/api\/work-board\/task-types$/);
      return Promise.resolve(response(payload, ok));
    });
  }

  async function openMenu() {
    const button = screen.getByRole("button", { name: "New task" });
    fireEvent.click(button);
    return { button, menu: await screen.findByRole("menu", { name: "New task" }) };
  }

  it("lists exactly the task types the server reports, with their descriptions", async () => {
    serve({ task_types: SERVER_TYPES });
    render(<NewTaskMenu supported={SUPPORTED} onChoose={vi.fn()} />);
    const button = screen.getByRole("button", { name: "New task" });
    expect(button).toHaveAttribute("aria-haspopup", "menu");
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();

    await openMenu();
    expect(button).toHaveAttribute("aria-expanded", "true");
    const items = screen.getAllByRole("menuitem");
    expect(items.map((item) => item.getAttribute("data-task-type"))).toEqual(SERVER_TYPES.map((item) => item.id));
    SERVER_TYPES.forEach((type, index) => expect(items[index]).toHaveAccessibleName(type.label));
    expect(screen.getByRole("menuitem", { name: "Water the plants" })).toHaveAccessibleDescription("Plants get water.");
    // Read once on mount and again when the menu opened.
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("reads the list again each time it opens, keeping the shown list on screen meanwhile", async () => {
    let answer: TaskTypeItem[] = SERVER_TYPES;
    let release: () => void = () => {};
    fetchMock.mockImplementation(() => {
      const payload = { task_types: answer };
      return answer === SERVER_TYPES
        ? Promise.resolve(response(payload))
        : new Promise((done) => { release = () => done(response(payload)); });
    });
    render(<NewTaskMenu supported={SUPPORTED} onChoose={vi.fn()} />);
    await openMenu();
    expect(screen.getByRole("menuitem", { name: "Water the plants" })).not.toHaveAttribute("aria-disabled");
    fireEvent.keyDown(screen.getByRole("menuitem", { name: "Water the plants" }), { key: "Escape" });
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    const callsBefore = fetchMock.mock.calls.length;

    answer = SERVER_TYPES.map((item) => item.id === "alpha" ? { ...item, available: false, unavailable_reason: "Connect a garden first." } : item);
    fireEvent.click(screen.getByRole("button", { name: "New task" }));
    expect(fetchMock).toHaveBeenCalledTimes(callsBefore + 1);
    // The earlier list stays while the new one is read: no Loading flash.
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Water the plants" })).not.toHaveAttribute("aria-disabled");
    await act(async () => { release(); });
    const alpha = screen.getByRole("menuitem", { name: "Water the plants" });
    await waitFor(() => expect(alpha).toHaveAttribute("aria-disabled", "true"));
    expect(alpha).toHaveAccessibleDescription("Plants get water. Connect a garden first.");
  });

  it("chooses an available type, closes the menu and leaves focus on the button", async () => {
    serve({ task_types: SERVER_TYPES });
    const onChoose = vi.fn(() => {
      expect(document.activeElement).toBe(screen.getByRole("button", { name: "New task" }));
    });
    render(<NewTaskMenu supported={SUPPORTED} onChoose={onChoose} />);
    const { button } = await openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Sweep the floor" }));
    expect(onChoose).toHaveBeenCalledTimes(1);
    expect(onChoose).toHaveBeenCalledWith("gamma");
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(document.activeElement).toBe(button);
  });

  it("shows a type that can't start with its reason and does not choose it", async () => {
    serve({ task_types: SERVER_TYPES });
    const onChoose = vi.fn();
    render(<NewTaskMenu supported={SUPPORTED} onChoose={onChoose} />);
    await openMenu();
    const blocked = await screen.findByRole("menuitem", { name: "Feed the cat" });
    expect(blocked).toHaveAttribute("aria-disabled", "true");
    expect(blocked).toHaveAccessibleDescription("The cat gets fed. Needs a model in Settings → Model.");
    fireEvent.click(blocked);
    const unknown = screen.getByRole("menuitem", { name: "Paint the fence" });
    expect(unknown).toHaveAttribute("aria-disabled", "true");
    expect(unknown).toHaveAccessibleDescription(`A kind this cockpit has no form for. ${UNSUPPORTED_TASK_TYPE_REASON}`);
    fireEvent.click(unknown);
    expect(onChoose).not.toHaveBeenCalled();
    expect(screen.getByRole("menu")).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Water the plants" })).not.toHaveAttribute("aria-disabled");
  });

  it("moves with the arrow keys, Home and End, chooses with Enter, and Escape returns focus", async () => {
    serve({ task_types: SERVER_TYPES });
    const onChoose = vi.fn();
    render(<NewTaskMenu supported={SUPPORTED} onChoose={onChoose} />);
    await screen.findByRole("button", { name: "New task" });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const button = screen.getByRole("button", { name: "New task" });
    button.focus();

    fireEvent.keyDown(button, { key: "ArrowDown" });
    const first = await screen.findByRole("menuitem", { name: "Water the plants" });
    await waitFor(() => expect(document.activeElement).toBe(first));
    fireEvent.keyDown(first, { key: "ArrowDown" });
    expect(document.activeElement).toBe(screen.getByRole("menuitem", { name: "Feed the cat" }));
    fireEvent.keyDown(document.activeElement as Element, { key: "End" });
    expect(document.activeElement).toBe(screen.getByRole("menuitem", { name: "Paint the fence" }));
    fireEvent.keyDown(document.activeElement as Element, { key: "ArrowDown" });
    expect(document.activeElement).toBe(first);
    fireEvent.keyDown(first, { key: "ArrowUp" });
    expect(document.activeElement).toBe(screen.getByRole("menuitem", { name: "Paint the fence" }));
    fireEvent.keyDown(document.activeElement as Element, { key: "Home" });
    expect(document.activeElement).toBe(first);

    // Enter on a type that can't start does nothing.
    fireEvent.keyDown(first, { key: "ArrowDown" });
    fireEvent.keyDown(document.activeElement as Element, { key: "Enter" });
    expect(onChoose).not.toHaveBeenCalled();

    fireEvent.keyDown(document.activeElement as Element, { key: "Escape" });
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(document.activeElement).toBe(button);
    expect(button).toHaveAttribute("aria-expanded", "false");

    fireEvent.keyDown(button, { key: "ArrowUp" });
    const last = await screen.findByRole("menuitem", { name: "Paint the fence" });
    await waitFor(() => expect(document.activeElement).toBe(last));
    fireEvent.keyDown(last, { key: "ArrowUp" });
    fireEvent.keyDown(document.activeElement as Element, { key: "Enter" });
    expect(onChoose).toHaveBeenCalledWith("gamma");
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(document.activeElement).toBe(button);
  });

  it("closes when you press outside it", async () => {
    serve({ task_types: SERVER_TYPES });
    render(<div><NewTaskMenu supported={SUPPORTED} onChoose={vi.fn()} /><p>Outside</p></div>);
    await openMenu();
    fireEvent.mouseDown(screen.getByText("Outside"));
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
  });

  it("says it is loading until the list arrives", async () => {
    let resolve: (value: ReturnType<typeof response>) => void = () => {};
    fetchMock.mockImplementation(() => new Promise((done) => { resolve = done; }));
    render(<NewTaskMenu supported={SUPPORTED} onChoose={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "New task" }));
    expect(screen.getByRole("status")).toHaveTextContent("Loading the kinds of task you can start…");
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    await act(async () => { resolve(response({ task_types: SERVER_TYPES })); });
    expect(await screen.findByRole("menu", { name: "New task" })).toBeInTheDocument();
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("menuitem", { name: "Water the plants" })));
  });

  it.each([
    ["a failed request", () => Promise.resolve(response({ detail: "nope" }, false, 500))],
    ["a lost connection", () => Promise.reject(new TypeError("connection lost"))],
    ["an answer that is not a task-type list", () => Promise.resolve(response({ unexpected: true }))],
  ])("shows an error with Try again after %s, and Try again reads the list again", async (_name, failure) => {
    // Both the read on mount and the read on open fail.
    fetchMock.mockImplementationOnce(failure);
    fetchMock.mockImplementationOnce(failure);
    fetchMock.mockImplementation(() => Promise.resolve(response({ task_types: SERVER_TYPES })));
    render(<NewTaskMenu supported={SUPPORTED} onChoose={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "New task" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("The list of tasks you can start didn't load.");
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("menuitem", { name: "Water the plants" })).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("chooses with Space on key up, so the release never clicks New task", async () => {
    serve({ task_types: SERVER_TYPES });
    const onChoose = vi.fn();
    render(<NewTaskMenu supported={SUPPORTED} onChoose={onChoose} />);
    const { button } = await openMenu();
    const item = await screen.findByRole("menuitem", { name: "Water the plants" });
    await waitFor(() => expect(document.activeElement).toBe(item));
    // Key down only prevents the item's own activation; nothing is chosen yet.
    expect(fireEvent.keyDown(item, { key: " " })).toBe(false);
    expect(onChoose).not.toHaveBeenCalled();
    expect(screen.getByRole("menu")).toBeInTheDocument();
    fireEvent.keyUp(item, { key: " " });
    expect(onChoose).toHaveBeenCalledTimes(1);
    expect(onChoose).toHaveBeenCalledWith("alpha");
    expect(document.activeElement).toBe(button);
    expect(button).toHaveAttribute("aria-expanded", "false");
    // jsdom sends no click on Space release; in a browser that release now
    // arrives after choosing, on New task, whose own key-up does nothing.
    // Enter's default is prevented too, so it never also clicks.
    fireEvent.click(button);
    const again = await screen.findByRole("menuitem", { name: "Sweep the floor" });
    again.focus();
    expect(fireEvent.keyDown(again, { key: "Enter" })).toBe(false);
    expect(onChoose).toHaveBeenLastCalledWith("gamma");
  });

  it("closes on Tab, which moves on from New task", async () => {
    serve({ task_types: SERVER_TYPES });
    render(<NewTaskMenu supported={SUPPORTED} onChoose={vi.fn()} />);
    const { button, menu } = await openMenu();
    expect(button).toHaveAttribute("aria-controls");
    expect(document.getElementById(button.getAttribute("aria-controls") ?? "")).toContainElement(menu);
    const item = screen.getByRole("menuitem", { name: "Water the plants" });
    // Tab is not prevented: focus is put on New task, the point the browser's
    // own Tab then moves on from (jsdom does not perform that move).
    expect(fireEvent.keyDown(item, { key: "Tab" })).toBe(true);
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(document.activeElement).toBe(button);
    expect(button).not.toHaveAttribute("aria-controls");
  });

  it("keeps the shown list when reading it again fails", async () => {
    serve({ task_types: SERVER_TYPES });
    render(<NewTaskMenu supported={SUPPORTED} onChoose={vi.fn()} />);
    await openMenu();
    const first = await screen.findByRole("menuitem", { name: "Water the plants" });
    fireEvent.keyDown(first, { key: "Escape" });
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();

    const callsBefore = fetchMock.mock.calls.length;
    let fail: () => void = () => {};
    fetchMock.mockImplementation(() => new Promise((_done, reject) => { fail = () => reject(new TypeError("connection lost")); }));
    fireEvent.click(screen.getByRole("button", { name: "New task" }));
    expect(fetchMock).toHaveBeenCalledTimes(callsBefore + 1);
    await act(async () => { fail(); });
    // The failed reload leaves the list on screen, with no error in its place.
    await waitFor(() => expect(screen.queryByRole("status")).not.toBeInTheDocument());
    expect(screen.getByRole("menu", { name: "New task" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Water the plants" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("aborts a superseded read and the read in flight on unmount", async () => {
    const signals: AbortSignal[] = [];
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.signal) signals.push(init.signal);
      return new Promise(() => {});
    });
    const view = render(<NewTaskMenu supported={SUPPORTED} onChoose={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "New task" }));
    expect(signals).toHaveLength(2);
    expect(signals[0]?.aborted).toBe(true);
    expect(signals[1]?.aborted).toBe(false);
    view.unmount();
    expect(signals[1]?.aborted).toBe(true);
  });

  const viewport = { width: window.innerWidth, height: window.innerHeight };
  function setViewport(width: number, height: number) {
    Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: width });
    Object.defineProperty(window, "innerHeight", { configurable: true, writable: true, value: height });
  }
  afterEach(() => setViewport(viewport.width, viewport.height));

  function boxAt(left: number, right: number, top: number, bottom: number): DOMRect {
    return { left, right, top, bottom, width: right - left, height: bottom - top, x: left, y: top, toJSON: () => ({}) } as DOMRect;
  }

  it.each([
    ["near the left edge", boxAt(8, 108, 10, 40), "start", { left: "8px", right: "" }],
    ["near the right edge", boxAt(900, 1000, 10, 40), "end", { left: "", right: "24px" }],
  ])("opens toward the side of the window with more room when the button is %s", async (_where, box, align, edges) => {
    serve({ task_types: SERVER_TYPES });
    setViewport(1024, 768);
    render(<NewTaskMenu supported={SUPPORTED} onChoose={vi.fn()} />);
    vi.spyOn(screen.getByRole("button", { name: "New task" }), "getBoundingClientRect").mockReturnValue(box);
    const { button } = await openMenu();
    const popup = document.getElementById(button.getAttribute("aria-controls") ?? "");
    expect(popup).toHaveAttribute("data-align", align);
    expect(popup).toHaveAttribute("data-side", "below");
    expect(popup?.style.left).toBe(edges.left);
    expect(popup?.style.right).toBe(edges.right);
    // 4 px under the button, capped to the room left above a 16 px margin.
    expect(popup?.style.top).toBe("44px");
    expect(popup?.style.maxHeight).toBe(`${768 - 40 - 4 - 16}px`);
  });

  it("draws the popup in a portal outside its panel, with fixed coordinates from the button", async () => {
    serve({ task_types: SERVER_TYPES });
    setViewport(1024, 768);
    const view = render(<section aria-label="Work panel" style={{ overflow: "auto", height: 100 }}><NewTaskMenu supported={SUPPORTED} onChoose={vi.fn()} /></section>);
    vi.spyOn(screen.getByRole("button", { name: "New task" }), "getBoundingClientRect").mockReturnValue(boxAt(200, 300, 100, 130));
    const { button, menu } = await openMenu();
    const popup = document.getElementById(button.getAttribute("aria-controls") ?? "");
    expect(popup?.parentElement).toBe(document.body);
    expect(view.container.contains(popup)).toBe(false);
    expect(popup).toContainElement(menu);
    expect(popup?.style.position).toBe("fixed");
    expect(popup?.style.top).toBe("134px");
    expect(popup?.style.left).toBe("200px");
    // A press on the portalled popup is inside the menu, not outside it.
    fireEvent.mouseDown(screen.getByRole("menuitem", { name: "Water the plants" }));
    expect(screen.getByRole("menu")).toBeInTheDocument();
  });

  it("opens upward when there is little room below, and follows the button on scroll", async () => {
    serve({ task_types: SERVER_TYPES });
    setViewport(1024, 600);
    render(<NewTaskMenu supported={SUPPORTED} onChoose={vi.fn()} />);
    const rect = vi.spyOn(screen.getByRole("button", { name: "New task" }), "getBoundingClientRect").mockReturnValue(boxAt(20, 120, 500, 530));
    const { button } = await openMenu();
    const popup = () => document.getElementById(button.getAttribute("aria-controls") ?? "");
    expect(popup()).toHaveAttribute("data-side", "above");
    expect(popup()?.style.bottom).toBe(`${600 - 500 + 4}px`);
    expect(popup()?.style.maxHeight).toBe(`${500 - 4 - 16}px`);

    // Scrolling any container (captured on window) places it again.
    rect.mockReturnValue(boxAt(20, 120, 100, 130));
    act(() => { document.body.dispatchEvent(new Event("scroll")); });
    expect(popup()).toHaveAttribute("data-side", "below");
    expect(popup()?.style.top).toBe("134px");
  });

  it("keeps the popup clear of the shell header and the bottom section bar", async () => {
    serve({ task_types: SERVER_TYPES });
    setViewport(390, 844);
    render(
      <div className="cockpit-shell">
        <header className="cockpit-shell-header" data-testid="header" />
        <NewTaskMenu supported={SUPPORTED} onChoose={vi.fn()} />
        <nav className="cockpit-section-nav" data-testid="nav" />
      </div>,
    );
    vi.spyOn(screen.getByTestId("header"), "getBoundingClientRect").mockReturnValue(boxAt(0, 390, 0, 70));
    const navBox = vi.spyOn(screen.getByTestId("nav"), "getBoundingClientRect").mockReturnValue(boxAt(0, 390, 790, 844));
    const rect = vi.spyOn(screen.getByRole("button", { name: "New task" }), "getBoundingClientRect").mockReturnValue(boxAt(20, 120, 580, 610));
    const { button } = await openMenu();
    const popup = () => document.getElementById(button.getAttribute("aria-controls") ?? "");
    // Room below is 790 - 610 - 4 - 16 = 160, above is 580 - 70 - 4 - 16 = 490.
    expect(popup()).toHaveAttribute("data-side", "above");
    expect(popup()?.style.maxHeight).toBe("490px");
    expect(popup()?.style.bottom).toBe(`${844 - 580 + 4}px`);

    // Opening downward, the bar at the bottom caps the height instead of the window.
    rect.mockReturnValue(boxAt(20, 120, 200, 230));
    act(() => { document.body.dispatchEvent(new Event("scroll")); });
    expect(popup()).toHaveAttribute("data-side", "below");
    expect(popup()?.style.maxHeight).toBe(`${790 - 230 - 4 - 16}px`);

    // A section bar beside the button (the desktop sidebar) does not cap it.
    navBox.mockReturnValue(boxAt(0, 200, 0, 844));
    act(() => { document.body.dispatchEvent(new Event("scroll")); });
    expect(popup()?.style.maxHeight).toBe(`${844 - 230 - 4 - 16}px`);
  });

  it("says when the server offers no task types", async () => {
    serve({ task_types: [] });
    render(<NewTaskMenu supported={SUPPORTED} onChoose={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "New task" }));
    expect(await screen.findByRole("heading", { name: "No kinds of task are offered right now" })).toBeInTheDocument();
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
  });

  it("keeps only well-formed, distinct entries from the answer", () => {
    expect(parseTaskTypes(null)).toBeNull();
    expect(parseTaskTypes({ task_types: "x" })).toBeNull();
    expect(parseTaskTypes({ task_types: [
      SERVER_TYPES[0], { ...SERVER_TYPES[0], label: "Duplicate" }, { id: "", label: "No id", description: "", available: true },
      { id: "no-flag", label: "No flag", description: "" },
    ] })).toEqual([SERVER_TYPES[0]]);
  });
});
