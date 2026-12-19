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

private final class StatusBarDelegate: NSObject {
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
    var presetItems: [NSMenuItem] = []
    var activeHotkey: String = "Option+Space"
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
    StatusBarState.shared.toggleHudItem?.title = "Toggle Voice HUD  (\(formatHotkeyLabel(hotkey)))"
    let normalized = hotkey.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    for item in StatusBarState.shared.presetItems {
        let preset = (item.representedObject as? String ?? "").lowercased()
        item.state = (preset == normalized) ? .on : .off
    }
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

            let toggleItem = NSMenuItem(
                title: "Toggle Voice HUD",
                action: #selector(StatusBarDelegate.onToggleHud(_:)),
                keyEquivalent: ""
            )
            toggleItem.target = delegate
            menu.addItem(toggleItem)
            StatusBarState.shared.toggleHudItem = toggleItem

            let consoleItem = NSMenuItem(
                title: "Open Full RPG Console",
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
                title: "Custom Key in Armory…",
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
                title: "Sunlit Kingdom (Light)",
                action: #selector(StatusBarDelegate.onSelectTheme(_:)),
                keyEquivalent: ""
            )
            sunlitItem.target = delegate
            sunlitItem.representedObject = "light"
            themeMenu.addItem(sunlitItem)

            let starlightItem = NSMenuItem(
                title: "Royal Starlight (Dark)",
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

@_cdecl("seraph_mac_teardown_status_bar")
public func seraph_mac_teardown_status_bar() {
    runOnMainSync {
        if let item = StatusBarState.shared.statusItem {
            NSStatusBar.system.removeStatusItem(item)
            StatusBarState.shared.statusItem = nil
        }
        StatusBarState.shared.toggleHudItem = nil
        StatusBarState.shared.presetItems = []
        StatusBarState.shared.callback = nil
    }
}
