import Darwin
import Foundation
import UserNotifications

public typealias SeraphMacNotificationClickCallback = @convention(c) (UnsafePointer<CChar>?) -> Void

private let notifyStateLock = NSLock()
private var delegateInstalled = false

private final class NotifyResultBox: @unchecked Sendable {
    private let lock = NSLock()
    private var code: Int32 = 3

    func set(_ value: Int32) {
        lock.lock()
        code = value
        lock.unlock()
    }

    func get() -> Int32 {
        lock.lock()
        let out = code
        lock.unlock()
        return out
    }
}

private final class SeraphMacNotificationDelegate: NSObject, UNUserNotificationCenterDelegate {
    static let shared = SeraphMacNotificationDelegate()
    var onClick: SeraphMacNotificationClickCallback?

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .sound])
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        notifyStateLock.lock()
        let cb = onClick
        notifyStateLock.unlock()

        if let deepLink = response.notification.request.content.userInfo["deep_link"] as? String,
           !deepLink.isEmpty,
           let callback = cb {
            deepLink.withCString { cStr in
                callback(cStr)
            }
        }
        completionHandler()
    }
}

private func ensureDelegateInstalled() {
    notifyStateLock.lock()
    let shouldInstall = !delegateInstalled
    if shouldInstall {
        delegateInstalled = true
    }
    notifyStateLock.unlock()

    guard shouldInstall else { return }
    let install = {
        UNUserNotificationCenter.current().delegate = SeraphMacNotificationDelegate.shared
    }
    if Thread.isMainThread {
        install()
    } else {
        DispatchQueue.main.async(execute: install)
    }
}

@_cdecl("seraph_mac_notify_set_click_callback")
public func seraph_mac_notify_set_click_callback(_ cb: SeraphMacNotificationClickCallback?) {
    guard Bundle.main.bundleIdentifier != nil else { return }
    notifyStateLock.lock()
    SeraphMacNotificationDelegate.shared.onClick = cb
    notifyStateLock.unlock()
    ensureDelegateInstalled()
}

/// Returns:
///   0 = delivered (`center.add` succeeded)
///   1 = unbundled process (`Bundle.main.bundleIdentifier == nil`; caller may fall back)
///   2 = notification permission denied / not granted (caller must NOT fall back)
///   3 = delivery error, timeout, or invoked on main thread (caller must NOT fall back)
@_cdecl("seraph_mac_notify_show")
public func seraph_mac_notify_show(
    _ idPtr: UnsafePointer<CChar>?,
    _ titlePtr: UnsafePointer<CChar>?,
    _ bodyPtr: UnsafePointer<CChar>?,
    _ deepLinkPtr: UnsafePointer<CChar>?
) -> Int32 {
    guard Bundle.main.bundleIdentifier != nil else { return 1 }
    guard !Thread.isMainThread else { return 3 }

    let identifier = idPtr.map { String(cString: $0) }?.trimmingCharacters(in: .whitespacesAndNewlines)
    let reqId = (identifier?.isEmpty == false) ? identifier! : UUID().uuidString
    let title = titlePtr.map { String(cString: $0) } ?? "Seraph"
    let body = bodyPtr.map { String(cString: $0) } ?? ""
    let deepLink = deepLinkPtr.map { String(cString: $0) }?.trimmingCharacters(in: .whitespacesAndNewlines)

    ensureDelegateInstalled()

    let center = UNUserNotificationCenter.current()
    let content = UNMutableNotificationContent()
    content.title = title
    content.body = body
    content.sound = .default
    if let link = deepLink, !link.isEmpty {
        content.userInfo = ["deep_link": link]
    }

    let request = UNNotificationRequest(identifier: reqId, content: content, trigger: nil)
    let box = NotifyResultBox()
    let sem = DispatchSemaphore(value: 0)

    center.getNotificationSettings { settings in
        switch settings.authorizationStatus {
        case .authorized, .provisional:
            center.add(request) { err in
                box.set(err == nil ? 0 : 3)
                sem.signal()
            }
        case .notDetermined:
            center.requestAuthorization(options: [.alert, .sound]) { granted, _ in
                if granted {
                    center.add(request) { err in
                        box.set(err == nil ? 0 : 3)
                        sem.signal()
                    }
                } else {
                    box.set(2)
                    sem.signal()
                }
            }
        default:
            box.set(2)
            sem.signal()
        }
    }

    let waitResult = sem.wait(timeout: .now() + 5.0)
    if waitResult == .timedOut {
        return 3
    }
    return box.get()
}
