import AppKit
import Foundation
import QuartzCore

final class SeraphHudPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

private final class PanelState {
    static let shared = PanelState()
    let lock = NSLock()
    var hudPanel: SeraphHudPanel?
    var shellWindow: NSWindow?
    weak var mainWindow: NSWindow?
    var lastToggleMs: Double = 0.0
    var transitionToken: UInt64 = 0
    var isShowing = false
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
        PanelState.shared.lock.lock()
        let alreadyPrepared = PanelState.shared.hudPanel != nil
        PanelState.shared.lock.unlock()
        if alreadyPrepared {
            return true
        }

        let frame = shellWindow.frame.width > 0
            ? shellWindow.frame
            : NSRect(x: 0, y: 0, width: 480, height: 420)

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
        panel.isMovableByWindowBackground = false

        if let contentView = shellWindow.contentView {
            let bounds = NSRect(x: 0, y: 0, width: frame.width, height: frame.height)
            contentView.frame = bounds
            contentView.autoresizingMask = [.width, .height]
            for subview in contentView.subviews {
                subview.frame = bounds
                subview.autoresizingMask = [.width, .height]
            }
            panel.contentView = contentView
            contentView.layoutSubtreeIfNeeded()
        }
        shellWindow.orderOut(nil)
        panel.orderOut(nil)

        PanelState.shared.lock.lock()
        PanelState.shared.shellWindow = shellWindow
        PanelState.shared.hudPanel = panel
        PanelState.shared.isShowing = false
        PanelState.shared.lock.unlock()
        return true
    }
}

private func targetTopCenterOrigin(_ panel: NSPanel) -> NSPoint? {
    let mouse = NSEvent.mouseLocation
    let targetScreen = NSScreen.screens.first(where: { NSMouseInRect(mouse, $0.frame, false) }) ?? NSScreen.main
    guard let visible = targetScreen?.visibleFrame else { return nil }
    let size = panel.frame.size
    let x = visible.origin.x + ((visible.width - size.width) / 2.0)
    let y = visible.origin.y + visible.height - size.height - 10.0
    return NSPoint(x: x.rounded(), y: y.rounded())
}

@_cdecl("seraph_mac_register_main_window")
public func seraph_mac_register_main_window(_ mainWindowPtr: UnsafeMutableRawPointer?) {
    runOnMainSync {
        guard let ptr = mainWindowPtr else { return }
        let mainWin = Unmanaged<NSWindow>.fromOpaque(ptr).takeUnretainedValue()
        PanelState.shared.lock.lock()
        PanelState.shared.mainWindow = mainWin
        PanelState.shared.lock.unlock()
    }
}

@_cdecl("seraph_mac_is_main_window_open")
public func seraph_mac_is_main_window_open() -> Bool {
    return runOnMainSync {
        PanelState.shared.lock.lock()
        let mainWin = PanelState.shared.mainWindow
        PanelState.shared.lock.unlock()
        guard let mainWin = mainWin else { return false }
        return mainWin.isVisible || mainWin.isMiniaturized
    }
}

@_cdecl("seraph_mac_bring_main_window_to_front")
public func seraph_mac_bring_main_window_to_front() -> Bool {
    return runOnMainSync {
        PanelState.shared.lock.lock()
        PanelState.shared.transitionToken &+= 1
        PanelState.shared.isShowing = false
        let panel = PanelState.shared.hudPanel
        let mainWin = PanelState.shared.mainWindow
        PanelState.shared.lock.unlock()
        panel?.orderOut(nil)
        guard let mainWin = mainWin else { return false }
        if mainWin.isMiniaturized {
            mainWin.deminiaturize(nil)
        }
        NSApp.setActivationPolicy(.regular)
        seraph_mac_ensure_status_bar_visible()
        NSApp.activate(ignoringOtherApps: true)
        mainWin.makeKeyAndOrderFront(nil)
        return true
    }
}

private func animateShowPanel(_ panel: NSPanel) {
    PanelState.shared.lock.lock()
    PanelState.shared.transitionToken &+= 1
    PanelState.shared.isShowing = true
    PanelState.shared.lock.unlock()

    // Float cleanly above the main window without hiding it or demoting activation policy.
    guard let target = targetTopCenterOrigin(panel) else {
        panel.alphaValue = 1.0
        panel.orderFrontRegardless()
        return
    }
    if !NSApp.isRunning {
        panel.setFrameOrigin(target)
        panel.alphaValue = 1.0
        panel.orderFrontRegardless()
        return
    }
    panel.alphaValue = 0.0
    panel.setFrameOrigin(NSPoint(x: target.x, y: target.y + 10.0))
    panel.orderFrontRegardless()
    NSAnimationContext.runAnimationGroup { ctx in
        ctx.duration = 0.14
        ctx.timingFunction = CAMediaTimingFunction(name: .easeOut)
        panel.animator().alphaValue = 1.0
        panel.animator().setFrameOrigin(target)
    }
}

private func animateHidePanel(_ panel: NSPanel) {
    PanelState.shared.lock.lock()
    PanelState.shared.transitionToken &+= 1
    let token = PanelState.shared.transitionToken
    PanelState.shared.isShowing = false
    PanelState.shared.lock.unlock()

    NSAnimationContext.runAnimationGroup({ ctx in
        ctx.duration = 0.10
        ctx.timingFunction = CAMediaTimingFunction(name: .easeIn)
        panel.animator().alphaValue = 0.0
    }, completionHandler: {
        DispatchQueue.main.async {
            PanelState.shared.lock.lock()
            let matches = PanelState.shared.transitionToken == token
            PanelState.shared.lock.unlock()
            guard matches else { return }
            panel.orderOut(nil)
            panel.alphaValue = 1.0
        }
    })
}

@_cdecl("seraph_mac_show_hud_panel")
public func seraph_mac_show_hud_panel() -> Double {
    return runOnMainSync {
        PanelState.shared.lock.lock()
        let panel = PanelState.shared.hudPanel
        PanelState.shared.lock.unlock()
        guard let panel = panel else {
            return -1.0
        }
        let start = CFAbsoluteTimeGetCurrent()
        animateShowPanel(panel)
        let elapsedMs = (CFAbsoluteTimeGetCurrent() - start) * 1000.0
        PanelState.shared.lock.lock()
        PanelState.shared.lastToggleMs = elapsedMs
        PanelState.shared.lock.unlock()
        return elapsedMs
    }
}

@_cdecl("seraph_mac_focus_hud_panel")
public func seraph_mac_focus_hud_panel() {
    runOnMainSync {
        PanelState.shared.lock.lock()
        let panel = PanelState.shared.hudPanel
        let showing = PanelState.shared.isShowing
        PanelState.shared.lock.unlock()
        guard showing, let panel = panel else { return }
        panel.makeKeyAndOrderFront(nil)
    }
}

@_cdecl("seraph_mac_hide_hud_panel")
public func seraph_mac_hide_hud_panel() {
    runOnMainSync {
        PanelState.shared.lock.lock()
        let panel = PanelState.shared.hudPanel
        PanelState.shared.lock.unlock()
        guard let panel = panel else { return }
        animateHidePanel(panel)
    }
}

@_cdecl("seraph_mac_hide_hud_panel_immediate")
public func seraph_mac_hide_hud_panel_immediate() {
    runOnMainSync {
        PanelState.shared.lock.lock()
        PanelState.shared.transitionToken &+= 1
        PanelState.shared.isShowing = false
        let panel = PanelState.shared.hudPanel
        PanelState.shared.lock.unlock()
        guard let panel = panel else { return }
        panel.orderOut(nil)
        panel.alphaValue = 1.0
    }
}

@_cdecl("seraph_mac_set_hud_height")
public func seraph_mac_set_hud_height(_ height: Double) {
    let clamped = min(520.0, max(120.0, height.isFinite ? height : 420.0))
    runOnMainSync {
        PanelState.shared.lock.lock()
        let panel = PanelState.shared.hudPanel
        let showing = PanelState.shared.isShowing
        PanelState.shared.lock.unlock()
        guard let panel = panel else { return }
        var frame = panel.frame
        if abs(frame.size.height - clamped) < 1.0 {
            return
        }
        frame.size.height = clamped
        if let target = targetTopCenterOrigin(panel) {
            frame.origin.x = target.x
            frame.origin.y = target.y + (panel.frame.size.height - clamped)
        } else {
            let topEdge = frame.origin.y + panel.frame.size.height
            frame.origin.y = topEdge - clamped
        }
        NSAnimationContext.runAnimationGroup { ctx in
            ctx.duration = 0.0
            if showing {
                panel.animator().alphaValue = 1.0
            }
            panel.animator().setFrame(frame, display: true)
        }
        panel.setFrame(frame, display: true, animate: false)
    }
}

@_cdecl("seraph_mac_is_hud_visible")
public func seraph_mac_is_hud_visible() -> Bool {
    return runOnMainSync {
        PanelState.shared.lock.lock()
        let showing = PanelState.shared.isShowing && (PanelState.shared.hudPanel?.isVisible ?? false)
        PanelState.shared.lock.unlock()
        return showing
    }
}

@_cdecl("seraph_mac_last_hud_pop_ms")
public func seraph_mac_last_hud_pop_ms() -> Double {
    PanelState.shared.lock.lock()
    let ms = PanelState.shared.lastToggleMs
    PanelState.shared.lock.unlock()
    return ms
}

@_cdecl("seraph_mac_show_hud_after_launch")
public func seraph_mac_show_hud_after_launch() {
    PanelState.shared.lock.lock()
    let expectedToken = PanelState.shared.transitionToken
    PanelState.shared.lock.unlock()

    DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
        PanelState.shared.lock.lock()
        let matches = PanelState.shared.transitionToken == expectedToken
        let panel = PanelState.shared.hudPanel
        let mainWin = PanelState.shared.mainWindow
        PanelState.shared.lock.unlock()
        guard matches, let panel = panel else { return }
        if let mainWin = mainWin, mainWin.isVisible || mainWin.isMiniaturized {
            return
        }
        animateShowPanel(panel)
    }
}

@_cdecl("seraph_mac_expand_main_window")
public func seraph_mac_expand_main_window(_ mainWindowPtr: UnsafeMutableRawPointer?) {
    runOnMainSync {
        PanelState.shared.lock.lock()
        PanelState.shared.transitionToken &+= 1
        PanelState.shared.isShowing = false
        let panel = PanelState.shared.hudPanel
        PanelState.shared.lock.unlock()
        panel?.orderOut(nil)
        guard let ptr = mainWindowPtr else { return }
        let mainWin = Unmanaged<NSWindow>.fromOpaque(ptr).takeUnretainedValue()
        PanelState.shared.lock.lock()
        PanelState.shared.mainWindow = mainWin
        PanelState.shared.lock.unlock()
        if mainWin.isMiniaturized {
            mainWin.deminiaturize(nil)
        }
        NSApp.setActivationPolicy(.regular)
        seraph_mac_ensure_status_bar_visible()
        NSApp.activate(ignoringOtherApps: true)
        mainWin.makeKeyAndOrderFront(nil)
    }
}

@_cdecl("seraph_mac_hide_main_window")
public func seraph_mac_hide_main_window(_ mainWindowPtr: UnsafeMutableRawPointer?) {
    runOnMainSync {
        if let ptr = mainWindowPtr {
            let mainWin = Unmanaged<NSWindow>.fromOpaque(ptr).takeUnretainedValue()
            mainWin.orderOut(nil)
        }
        NSApp.setActivationPolicy(.accessory)
        seraph_mac_ensure_status_bar_visible()
    }
}
