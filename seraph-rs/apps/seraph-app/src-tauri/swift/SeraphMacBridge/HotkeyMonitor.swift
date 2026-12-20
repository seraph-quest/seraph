import Carbon
import Foundation

public typealias SeraphHotkeyCallback = @convention(c) (Bool) -> Void

private final class HotkeyMonitorState {
    static let shared = HotkeyMonitorState()
    var hotKeyRef: EventHotKeyRef?
    var nextHotKeyID: UInt32 = 1
    var eventHandlerRef: EventHandlerRef?
    var callback: SeraphHotkeyCallback?
}

private let seraphHotKeySignature: OSType = 0x53525048 // 'SRPH'

private func runOnMainSync<T>(_ block: () -> T) -> T {
    if Thread.isMainThread {
        return block()
    }
    return DispatchQueue.main.sync(execute: block)
}

private func parseHotkey(_ spec: String) -> (keyCode: UInt32, modifiers: UInt32)? {
    let parts = spec
        .split(separator: "+")
        .map { $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() }
        .filter { !$0.isEmpty }

    guard !parts.isEmpty else { return nil }

    var modifiers: UInt32 = 0
    var keyCode: UInt32? = nil
    var isFunctionKey = false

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
        default:
            guard keyCode == nil else {
                return nil
            }
            switch part {
            case "space":
                keyCode = UInt32(kVK_Space)
            case "tab":
                keyCode = UInt32(kVK_Tab)
            case "grave", "backquote":
                keyCode = UInt32(kVK_ANSI_Grave)
            case "minus":
                keyCode = UInt32(kVK_ANSI_Minus)
            case "equal":
                keyCode = UInt32(kVK_ANSI_Equal)
            case "bracketleft":
                keyCode = UInt32(kVK_ANSI_LeftBracket)
            case "bracketright":
                keyCode = UInt32(kVK_ANSI_RightBracket)
            case "semicolon":
                keyCode = UInt32(kVK_ANSI_Semicolon)
            case "quote":
                keyCode = UInt32(kVK_ANSI_Quote)
            case "slash":
                keyCode = UInt32(kVK_ANSI_Slash)
            case "0": keyCode = UInt32(kVK_ANSI_0)
            case "1": keyCode = UInt32(kVK_ANSI_1)
            case "2": keyCode = UInt32(kVK_ANSI_2)
            case "3": keyCode = UInt32(kVK_ANSI_3)
            case "4": keyCode = UInt32(kVK_ANSI_4)
            case "5": keyCode = UInt32(kVK_ANSI_5)
            case "6": keyCode = UInt32(kVK_ANSI_6)
            case "7": keyCode = UInt32(kVK_ANSI_7)
            case "8": keyCode = UInt32(kVK_ANSI_8)
            case "9": keyCode = UInt32(kVK_ANSI_9)
            case "f1": keyCode = UInt32(kVK_F1); isFunctionKey = true
            case "f2": keyCode = UInt32(kVK_F2); isFunctionKey = true
            case "f3": keyCode = UInt32(kVK_F3); isFunctionKey = true
            case "f4": keyCode = UInt32(kVK_F4); isFunctionKey = true
            case "f5": keyCode = UInt32(kVK_F5); isFunctionKey = true
            case "f6": keyCode = UInt32(kVK_F6); isFunctionKey = true
            case "f7": keyCode = UInt32(kVK_F7); isFunctionKey = true
            case "f8": keyCode = UInt32(kVK_F8); isFunctionKey = true
            case "f9": keyCode = UInt32(kVK_F9); isFunctionKey = true
            case "f10": keyCode = UInt32(kVK_F10); isFunctionKey = true
            case "f11": keyCode = UInt32(kVK_F11); isFunctionKey = true
            case "f12": keyCode = UInt32(kVK_F12); isFunctionKey = true
            case "a": keyCode = UInt32(kVK_ANSI_A)
            case "b": keyCode = UInt32(kVK_ANSI_B)
            case "c": keyCode = UInt32(kVK_ANSI_C)
            case "d": keyCode = UInt32(kVK_ANSI_D)
            case "e": keyCode = UInt32(kVK_ANSI_E)
            case "f": keyCode = UInt32(kVK_ANSI_F)
            case "g": keyCode = UInt32(kVK_ANSI_G)
            case "h": keyCode = UInt32(kVK_ANSI_H)
            case "i": keyCode = UInt32(kVK_ANSI_I)
            case "j": keyCode = UInt32(kVK_ANSI_J)
            case "k": keyCode = UInt32(kVK_ANSI_K)
            case "l": keyCode = UInt32(kVK_ANSI_L)
            case "m": keyCode = UInt32(kVK_ANSI_M)
            case "n": keyCode = UInt32(kVK_ANSI_N)
            case "o": keyCode = UInt32(kVK_ANSI_O)
            case "p": keyCode = UInt32(kVK_ANSI_P)
            case "q": keyCode = UInt32(kVK_ANSI_Q)
            case "r": keyCode = UInt32(kVK_ANSI_R)
            case "s": keyCode = UInt32(kVK_ANSI_S)
            case "t": keyCode = UInt32(kVK_ANSI_T)
            case "u": keyCode = UInt32(kVK_ANSI_U)
            case "v": keyCode = UInt32(kVK_ANSI_V)
            case "w": keyCode = UInt32(kVK_ANSI_W)
            case "x": keyCode = UInt32(kVK_ANSI_X)
            case "y": keyCode = UInt32(kVK_ANSI_Y)
            case "z": keyCode = UInt32(kVK_ANSI_Z)
            default:
                return nil
            }
        }
    }

    guard let resolvedKey = keyCode else {
        return nil
    }
    if !isFunctionKey && modifiers == 0 {
        return nil
    }
    return (resolvedKey, modifiers)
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
) -> Int32 {
    let spec = specPtr.map { String(cString: $0) } ?? "Option+Space"
    guard let (keyCode, modifiers) = parseHotkey(spec) else {
        return Int32(paramErr)
    }

    return runOnMainSync {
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
            guard installStatus == noErr else { return Int32(installStatus) }
            HotkeyMonitorState.shared.eventHandlerRef = handlerRef
        }

        HotkeyMonitorState.shared.nextHotKeyID &+= 1
        let candidateID = max(1, HotkeyMonitorState.shared.nextHotKeyID)
        let hotKeyID = EventHotKeyID(signature: seraphHotKeySignature, id: candidateID)
        var newRef: EventHotKeyRef?
        let regStatus = RegisterEventHotKey(
            keyCode,
            modifiers,
            hotKeyID,
            GetApplicationEventTarget(),
            0,
            &newRef
        )
        guard regStatus == noErr else { return Int32(regStatus) }

        if let existing = HotkeyMonitorState.shared.hotKeyRef {
            UnregisterEventHotKey(existing)
        }
        HotkeyMonitorState.shared.hotKeyRef = newRef
        HotkeyMonitorState.shared.callback = callback
        return Int32(noErr)
    }
}

@_cdecl("seraph_mac_unregister_hotkey")
public func seraph_mac_unregister_hotkey() {
    runOnMainSync {
        if let ref = HotkeyMonitorState.shared.hotKeyRef {
            UnregisterEventHotKey(ref)
            HotkeyMonitorState.shared.hotKeyRef = nil
        }
        HotkeyMonitorState.shared.callback = nil
    }
}
