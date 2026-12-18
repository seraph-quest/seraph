import Carbon
import Foundation

public typealias SeraphHotkeyCallback = @convention(c) (Bool) -> Void

private final class HotkeyMonitorState {
    static let shared = HotkeyMonitorState()
    var hotKeyRef: EventHotKeyRef?
    var eventHandlerRef: EventHandlerRef?
    var callback: SeraphHotkeyCallback?
}

private let seraphHotKeySignature: OSType = 0x53525048 // 'SRPH'

private func parseHotkey(_ spec: String) -> (keyCode: UInt32, modifiers: UInt32) {
    let parts = spec
        .split(separator: "+")
        .map { $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() }

    var modifiers: UInt32 = 0
    var keyCode: UInt32 = UInt32(kVK_Space)

    for part in parts {
        switch part {
        case "option", "opt", "alt":
            modifiers |= UInt32(optionKey)
        case "cmd", "command", "super":
            modifiers |= UInt32(cmdKey)
        case "ctrl", "control":
            modifiers |= UInt32(controlKey)
        case "shift":
            modifiers |= UInt32(shiftKey)
        case "space":
            keyCode = UInt32(kVK_Space)
        case "s":
            keyCode = UInt32(kVK_ANSI_S)
        case "k":
            keyCode = UInt32(kVK_ANSI_K)
        case "h":
            keyCode = UInt32(kVK_ANSI_H)
        default:
            break
        }
    }

    if modifiers == 0 {
        modifiers = UInt32(optionKey)
    }
    return (keyCode, modifiers)
}

private let hotkeyEventHandler: EventHandlerUPP = { _, event, _ in
    var hotKeyID = EventHotKeyID()
    let status = GetEventParameter(
        event,
        EventParamName(kEventParamDirectObject),
        EventParamType(typeEventHotKeyID),
        nil,
        MemoryLayout<EventHotKeyID>.size,
        nil,
        &hotKeyID
    )
    if status == noErr && hotKeyID.signature == seraphHotKeySignature {
        let kind = GetEventKind(event)
        let isPressed = (kind == UInt32(kEventHotKeyPressed))
        HotkeyMonitorState.shared.callback?(isPressed)
    }
    return noErr
}

@_cdecl("seraph_mac_register_hotkey")
public func seraph_mac_register_hotkey(
    _ specPtr: UnsafePointer<CChar>?,
    _ callback: SeraphHotkeyCallback?
) -> Bool {
    let spec = specPtr.map { String(cString: $0) } ?? "Option+Space"
    let (keyCode, modifiers) = parseHotkey(spec)

    if let existing = HotkeyMonitorState.shared.hotKeyRef {
        UnregisterEventHotKey(existing)
        HotkeyMonitorState.shared.hotKeyRef = nil
    }
    HotkeyMonitorState.shared.callback = callback

    if HotkeyMonitorState.shared.eventHandlerRef == nil {
        var eventSpecs = [
            EventTypeSpec(
                eventClass: OSType(kEventClassKeyboard),
                eventKind: UInt32(kEventHotKeyPressed)
            ),
            EventTypeSpec(
                eventClass: OSType(kEventClassKeyboard),
                eventKind: UInt32(kEventHotKeyReleased)
            ),
        ]
        var handlerRef: EventHandlerRef?
        let installStatus = InstallEventHandler(
            GetApplicationEventTarget(),
            hotkeyEventHandler,
            eventSpecs.count,
            &eventSpecs,
            nil,
            &handlerRef
        )
        guard installStatus == noErr else { return false }
        HotkeyMonitorState.shared.eventHandlerRef = handlerRef
    }

    let hotKeyID = EventHotKeyID(signature: seraphHotKeySignature, id: 1)
    var ref: EventHotKeyRef?
    let regStatus = RegisterEventHotKey(
        keyCode,
        modifiers,
        hotKeyID,
        GetApplicationEventTarget(),
        0,
        &ref
    )
    guard regStatus == noErr else { return false }
    HotkeyMonitorState.shared.hotKeyRef = ref
    return true
}

@_cdecl("seraph_mac_unregister_hotkey")
public func seraph_mac_unregister_hotkey() {
    if let existing = HotkeyMonitorState.shared.hotKeyRef {
        UnregisterEventHotKey(existing)
        HotkeyMonitorState.shared.hotKeyRef = nil
    }
    if let handler = HotkeyMonitorState.shared.eventHandlerRef {
        RemoveEventHandler(handler)
        HotkeyMonitorState.shared.eventHandlerRef = nil
    }
    HotkeyMonitorState.shared.callback = nil
}
