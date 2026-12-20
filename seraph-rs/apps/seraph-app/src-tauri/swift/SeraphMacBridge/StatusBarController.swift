import AppKit
import Foundation

public typealias SeraphStatusActionCallback = @convention(c) (Int32, UnsafePointer<CChar>?) -> Void

private enum StatusBarActionCode: Int32 {
    case toggleHud = 0
    case openConsole = 1
    case openTalkKeySettings = 2
    case selectPresetHotkey = 3
    case setTheme = 4
}

private let talkKeyPresets: [String] = [
    "Option+Space",
    "Option+S",
    "Option+D",
    "Ctrl+Space",
    "Cmd+Shift+Space",
    "F5",
]

private final class StatusBarDelegate: NSObject, NSMenuDelegate {
    func menuWillOpen(_ menu: NSMenu) {
        refreshDynamicMenuState()
    }

    @objc func onToggleHud(_ sender: Any?) {
        StatusBarState.shared.emit(StatusBarActionCode.toggleHud.rawValue, nil)
    }

    @objc func onOpenConsole(_ sender: Any?) {
        StatusBarState.shared.emit(StatusBarActionCode.openConsole.rawValue, nil)
    }

    @objc func onOpenTalkKeySettings(_ sender: Any?) {
        StatusBarState.shared.emit(StatusBarActionCode.openTalkKeySettings.rawValue, nil)
    }

    @objc func onSelectPresetHotkey(_ sender: NSMenuItem) {
        guard let preset = sender.representedObject as? String else { return }
        StatusBarState.shared.emit(StatusBarActionCode.selectPresetHotkey.rawValue, preset)
    }

    @objc func onSelectTheme(_ sender: NSMenuItem) {
        guard let theme = sender.representedObject as? String else { return }
        StatusBarState.shared.emit(StatusBarActionCode.setTheme.rawValue, theme)
    }

    @objc func onQuitApp(_ sender: Any?) {
        NSApp.terminate(nil)
    }
}

private final class StatusBarState {
    static let shared = StatusBarState()
    let delegate = StatusBarDelegate()
    var statusItem: NSStatusItem?
    var toggleHudItem: NSMenuItem?
    var hotkeyConflictItem: NSMenuItem?
    var presetItems: [NSMenuItem] = []
    var themeItems: [NSMenuItem] = []
    var activeHotkey: String = "Option+Space"
    var hotkeyConflict: String?
    var activeTheme: String = "light"
    var callback: SeraphStatusActionCallback?

    func emit(_ code: Int32, _ arg: String?) {
        guard let cb = callback else { return }
        if let arg = arg {
            arg.withCString { cStr in
                cb(code, cStr)
            }
        } else {
            cb(code, nil)
        }
    }
}

private func runOnMainSync<T>(_ block: () -> T) -> T {
    if Thread.isMainThread {
        return block()
    }
    return DispatchQueue.main.sync(execute: block)
}

private func formatHotkeyLabel(_ hotkey: String) -> String {
    return hotkey
        .replacingOccurrences(of: "Option+", with: "⌥ ")
        .replacingOccurrences(of: "Cmd+", with: "⌘ ")
        .replacingOccurrences(of: "Ctrl+", with: "⌃ ")
        .replacingOccurrences(of: "Shift+", with: "⇧ ")
}

private func refreshMenuHotkey(_ hotkey: String) {
    StatusBarState.shared.activeHotkey = hotkey
    let hudVisible = seraph_mac_is_hud_visible()
    let verb = hudVisible ? "Hide Voice HUD" : "Show Voice HUD"
    StatusBarState.shared.toggleHudItem?.title = "\(verb)  (\(formatHotkeyLabel(hotkey)))"
    let normalized = hotkey.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    for item in StatusBarState.shared.presetItems {
        let preset = (item.representedObject as? String ?? "").lowercased()
        item.state = (preset == normalized) ? .on : .off
    }
}

private func refreshMenuTheme(_ theme: String) {
    let normalized = theme.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    StatusBarState.shared.activeTheme = normalized
    for item in StatusBarState.shared.themeItems {
        let itemTheme = (item.representedObject as? String ?? "").lowercased()
        item.state = (itemTheme == normalized) ? .on : .off
    }
}

private func refreshHotkeyConflict(_ conflict: String?) {
    StatusBarState.shared.hotkeyConflict = conflict
    guard let conflictItem = StatusBarState.shared.hotkeyConflictItem else { return }
    if let msg = conflict, !msg.isEmpty {
        conflictItem.isHidden = false
        conflictItem.title = "⚠ Shortcut Conflict: \(StatusBarState.shared.activeHotkey)"
        conflictItem.toolTip = msg
    } else {
        conflictItem.isHidden = true
        conflictItem.toolTip = nil
    }
}

private func refreshDynamicMenuState() {
    refreshMenuHotkey(StatusBarState.shared.activeHotkey)
    refreshMenuTheme(StatusBarState.shared.activeTheme)
    refreshHotkeyConflict(StatusBarState.shared.hotkeyConflict)
}

@_cdecl("seraph_mac_setup_status_bar")
public func seraph_mac_setup_status_bar(
    _ hotkeyPtr: UnsafePointer<CChar>?,
    _ iconPtr: UnsafePointer<UInt8>?,
    _ iconLen: Int32,
    _ callback: SeraphStatusActionCallback?
) {
    let hotkey = hotkeyPtr.map { String(cString: $0) } ?? "Option+Space"
    let iconData: Data? = (iconPtr != nil && iconLen > 0)
        ? Data(bytes: iconPtr!, count: Int(iconLen))
        : nil
    runOnMainSync {
        StatusBarState.shared.callback = callback
        if StatusBarState.shared.statusItem == nil {
            let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
            item.autosaveName = "quest.seraph.desktop.statusbar"
            item.isVisible = true
            if let button = item.button {
                if let data = iconData, let customIcon = NSImage(data: data) {
                    customIcon.size = NSSize(width: 18, height: 18)
                    customIcon.isTemplate = true
                    customIcon.accessibilityDescription = "Seraph"
                    button.image = customIcon
                    button.imagePosition = .imageLeading
                } else if let symbol = NSImage(
                    systemSymbolName: "sparkles",
                    accessibilityDescription: "Seraph"
                ) {
                    symbol.isTemplate = true
                    button.image = symbol
                    button.imagePosition = .imageLeading
                }
                button.title = button.image == nil ? "✦ Seraph" : ""
                button.toolTip = "Seraph AI Companion"
            }

            let menu = NSMenu()
            let delegate = StatusBarState.shared.delegate
            menu.delegate = delegate

            let toggleItem = NSMenuItem(
                title: "Show Voice HUD",
                action: #selector(StatusBarDelegate.onToggleHud(_:)),
                keyEquivalent: ""
            )
            toggleItem.target = delegate
            menu.addItem(toggleItem)
            StatusBarState.shared.toggleHudItem = toggleItem

            let conflictItem = NSMenuItem(
                title: "⚠ Shortcut Conflict",
                action: #selector(StatusBarDelegate.onOpenTalkKeySettings(_:)),
                keyEquivalent: ""
            )
            conflictItem.target = delegate
            conflictItem.isHidden = true
            menu.addItem(conflictItem)
            StatusBarState.shared.hotkeyConflictItem = conflictItem

            let consoleItem = NSMenuItem(
                title: "Open Seraph",
                action: #selector(StatusBarDelegate.onOpenConsole(_:)),
                keyEquivalent: ""
            )
            consoleItem.target = delegate
            menu.addItem(consoleItem)

            menu.addItem(.separator())

            let talkKeyMenu = NSMenu()
            var presets: [NSMenuItem] = []
            for preset in talkKeyPresets {
                let sub = NSMenuItem(
                    title: preset,
                    action: #selector(StatusBarDelegate.onSelectPresetHotkey(_:)),
                    keyEquivalent: ""
                )
                sub.target = delegate
                sub.representedObject = preset
                talkKeyMenu.addItem(sub)
                presets.append(sub)
            }
            StatusBarState.shared.presetItems = presets
            talkKeyMenu.addItem(.separator())

            let customHotkeyItem = NSMenuItem(
                title: "Custom Talk Key…",
                action: #selector(StatusBarDelegate.onOpenTalkKeySettings(_:)),
                keyEquivalent: ""
            )
            customHotkeyItem.target = delegate
            talkKeyMenu.addItem(customHotkeyItem)

            let talkKeyRoot = NSMenuItem(title: "Talk Key", action: nil, keyEquivalent: "")
            talkKeyRoot.submenu = talkKeyMenu
            menu.addItem(talkKeyRoot)

            let themeMenu = NSMenu()
            let sunlitItem = NSMenuItem(
                title: "Sunlit (Light)",
                action: #selector(StatusBarDelegate.onSelectTheme(_:)),
                keyEquivalent: ""
            )
            sunlitItem.target = delegate
            sunlitItem.representedObject = "light"
            themeMenu.addItem(sunlitItem)

            let starlightItem = NSMenuItem(
                title: "Starlight (Dark)",
                action: #selector(StatusBarDelegate.onSelectTheme(_:)),
                keyEquivalent: ""
            )
            starlightItem.target = delegate
            starlightItem.representedObject = "dark"
            themeMenu.addItem(starlightItem)

            let systemItem = NSMenuItem(
                title: "Follow System",
                action: #selector(StatusBarDelegate.onSelectTheme(_:)),
                keyEquivalent: ""
            )
            systemItem.target = delegate
            systemItem.representedObject = "system"
            themeMenu.addItem(systemItem)

            StatusBarState.shared.themeItems = [sunlitItem, starlightItem, systemItem]

            let themeRoot = NSMenuItem(title: "Theme", action: nil, keyEquivalent: "")
            themeRoot.submenu = themeMenu
            menu.addItem(themeRoot)

            menu.addItem(.separator())

            let quitItem = NSMenuItem(
                title: "Quit Seraph",
                action: #selector(StatusBarDelegate.onQuitApp(_:)),
                keyEquivalent: "q"
            )
            quitItem.target = delegate
            menu.addItem(quitItem)

            item.menu = menu
            StatusBarState.shared.statusItem = item
        }
        refreshMenuHotkey(hotkey)
    }
}

@_cdecl("seraph_mac_update_status_bar_hotkey")
public func seraph_mac_update_status_bar_hotkey(_ hotkeyPtr: UnsafePointer<CChar>?) {
    let hotkey = hotkeyPtr.map { String(cString: $0) } ?? "Option+Space"
    runOnMainSync {
        refreshMenuHotkey(hotkey)
    }
}

@_cdecl("seraph_mac_update_status_bar_hotkey_status")
public func seraph_mac_update_status_bar_hotkey_status(
    _ hotkeyPtr: UnsafePointer<CChar>?,
    _ conflictPtr: UnsafePointer<CChar>?
) {
    let hotkeyArg = hotkeyPtr.map { String(cString: $0) }
    let conflict = conflictPtr.map { String(cString: $0) }
    runOnMainSync {
        let resolvedHotkey = hotkeyArg ?? StatusBarState.shared.activeHotkey
        StatusBarState.shared.activeHotkey = resolvedHotkey
        refreshMenuHotkey(resolvedHotkey)
        refreshHotkeyConflict(conflict)
    }
}

@_cdecl("seraph_mac_update_status_bar_theme")
public func seraph_mac_update_status_bar_theme(_ themePtr: UnsafePointer<CChar>?) {
    let theme = themePtr.map { String(cString: $0) } ?? "light"
    runOnMainSync {
        refreshMenuTheme(theme)
    }
}

@_cdecl("seraph_mac_ensure_status_bar_visible")
public func seraph_mac_ensure_status_bar_visible() {
    runOnMainSync {
        if let item = StatusBarState.shared.statusItem {
            item.isVisible = true
        }
    }
}

@_cdecl("seraph_mac_teardown_status_bar")
public func seraph_mac_teardown_status_bar() {
    runOnMainSync {
        if let item = StatusBarState.shared.statusItem {
            NSStatusBar.system.removeStatusItem(item)
            StatusBarState.shared.statusItem = nil
        }
        StatusBarState.shared.toggleHudItem = nil
        StatusBarState.shared.hotkeyConflictItem = nil
        StatusBarState.shared.presetItems = []
        StatusBarState.shared.themeItems = []
        StatusBarState.shared.hotkeyConflict = nil
        StatusBarState.shared.callback = nil
    }
}
