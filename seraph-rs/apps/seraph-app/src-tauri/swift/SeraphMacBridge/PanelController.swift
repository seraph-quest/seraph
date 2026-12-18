import AppKit
import Foundation

final class SeraphHudPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

private final class PanelState {
    static let shared = PanelState()
    var hudPanel: SeraphHudPanel?
    var shellWindow: NSWindow?
    var lastToggleMs: Double = 0.0
}

private func runOnMainSync<T>(_ block: () -> T) -> T {
    if Thread.isMainThread {
        return block()
    }
    return DispatchQueue.main.sync(execute: block)
}

@_cdecl("seraph_mac_prepare_hud_panel")
public func seraph_mac_prepare_hud_panel(_ hudWindowPtr: UnsafeMutableRawPointer?) -> Bool {
    guard let ptr = hudWindowPtr else { return false }
    return runOnMainSync {
        let shellWindow = Unmanaged<NSWindow>.fromOpaque(ptr).takeUnretainedValue()
        if PanelState.shared.hudPanel != nil {
            return true
        }

        let frame = shellWindow.frame.width > 0
            ? shellWindow.frame
            : NSRect(x: 0, y: 0, width: 580, height: 220)

        let panel = SeraphHudPanel(
            contentRect: frame,
            styleMask: [.nonactivatingPanel, .borderless],
            backing: .buffered,
            defer: false
        )
        panel.level = .statusBar
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
        panel.isFloatingPanel = true
        panel.hidesOnDeactivate = false
        panel.becomesKeyOnlyIfNeeded = true
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.isMovableByWindowBackground = true

        if let contentView = shellWindow.contentView {
            panel.contentView = contentView
        }
        shellWindow.orderOut(nil)
        panel.orderOut(nil)

        PanelState.shared.shellWindow = shellWindow
        PanelState.shared.hudPanel = panel
        return true
    }
}

private func positionPanelOnActiveScreen(_ panel: NSPanel) {
    let mouse = NSEvent.mouseLocation
    let targetScreen = NSScreen.screens.first(where: { NSMouseInRect(mouse, $0.frame, false) }) ?? NSScreen.main
    guard let visible = targetScreen?.visibleFrame else { return }
    let size = panel.frame.size
    let x = visible.origin.x + ((visible.width - size.width) / 2.0)
    let y = visible.origin.y + (visible.height * 0.72) - (size.height / 2.0)
    panel.setFrameOrigin(NSPoint(x: x.rounded(), y: y.rounded()))
}

@_cdecl("seraph_mac_toggle_hud_panel")
public func seraph_mac_toggle_hud_panel() -> Double {
    return runOnMainSync {
        guard let panel = PanelState.shared.hudPanel else {
            return -1.0
        }
        let start = CFAbsoluteTimeGetCurrent()
        if panel.isVisible {
            panel.orderOut(nil)
        } else {
            positionPanelOnActiveScreen(panel)
            panel.orderFrontRegardless()
        }
        let elapsedMs = (CFAbsoluteTimeGetCurrent() - start) * 1000.0
        PanelState.shared.lastToggleMs = elapsedMs
        return elapsedMs
    }
}

@_cdecl("seraph_mac_show_hud_panel")
public func seraph_mac_show_hud_panel() -> Double {
    return runOnMainSync {
        guard let panel = PanelState.shared.hudPanel else {
            return -1.0
        }
        let start = CFAbsoluteTimeGetCurrent()
        positionPanelOnActiveScreen(panel)
        panel.orderFrontRegardless()
        let elapsedMs = (CFAbsoluteTimeGetCurrent() - start) * 1000.0
        PanelState.shared.lastToggleMs = elapsedMs
        return elapsedMs
    }
}

@_cdecl("seraph_mac_hide_hud_panel")
public func seraph_mac_hide_hud_panel() {
    runOnMainSync {
        PanelState.shared.hudPanel?.orderOut(nil)
    }
}

@_cdecl("seraph_mac_is_hud_visible")
public func seraph_mac_is_hud_visible() -> Bool {
    return runOnMainSync {
        PanelState.shared.hudPanel?.isVisible ?? false
    }
}

@_cdecl("seraph_mac_last_hud_pop_ms")
public func seraph_mac_last_hud_pop_ms() -> Double {
    return PanelState.shared.lastToggleMs
}

@_cdecl("seraph_mac_expand_main_window")
public func seraph_mac_expand_main_window(_ mainWindowPtr: UnsafeMutableRawPointer?) {
    runOnMainSync {
        PanelState.shared.hudPanel?.orderOut(nil)
        NSApp.activate(ignoringOtherApps: true)
        if let ptr = mainWindowPtr {
            let mainWin = Unmanaged<NSWindow>.fromOpaque(ptr).takeUnretainedValue()
            mainWin.makeKeyAndOrderFront(nil)
        }
    }
}
