import Darwin
import Foundation
import Security

private let macKeychainService = "quest.seraph.desktop.session"
private let macKeychainAccount = "operator_cookie_v1"

@_cdecl("seraph_mac_keychain_save")
public func seraph_mac_keychain_save(_ valuePtr: UnsafePointer<CChar>?) -> Bool {
    guard let p = valuePtr, let data = String(cString: p).data(using: .utf8) else { return false }
    let baseQuery: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: macKeychainService,
        kSecAttrAccount as String: macKeychainAccount,
        kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
    ]
    var addQuery = baseQuery
    addQuery[kSecValueData as String] = data
    addQuery[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
    let addStatus = SecItemAdd(addQuery as CFDictionary, nil)
    if addStatus == errSecSuccess {
        return true
    }
    if addStatus == errSecDuplicateItem {
        let updateAttrs: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        ]
        return SecItemUpdate(baseQuery as CFDictionary, updateAttrs as CFDictionary) == errSecSuccess
    }
    return false
}

@_cdecl("seraph_mac_keychain_load")
public func seraph_mac_keychain_load() -> UnsafeMutablePointer<CChar>? {
    let query: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: macKeychainService,
        kSecAttrAccount as String: macKeychainAccount,
        kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
        kSecReturnData as String: true,
        kSecMatchLimit as String: kSecMatchLimitOne,
    ]
    var item: CFTypeRef?
    guard SecItemCopyMatching(query as CFDictionary, &item) == errSecSuccess,
          let data = item as? Data,
          let str = String(data: data, encoding: .utf8) else { return nil }
    return strdup(str)
}

@_cdecl("seraph_mac_keychain_free")
public func seraph_mac_keychain_free(_ ptr: UnsafeMutablePointer<CChar>?) {
    if let p = ptr { free(p) }
}

@_cdecl("seraph_mac_keychain_delete")
public func seraph_mac_keychain_delete() -> Bool {
    let query: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: macKeychainService,
        kSecAttrAccount as String: macKeychainAccount,
        kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
    ]
    let status = SecItemDelete(query as CFDictionary)
    return status == errSecSuccess || status == errSecItemNotFound
}

@_cdecl("seraph_mac_keychain_save_account")
public func seraph_mac_keychain_save_account(
    _ accountPtr: UnsafePointer<CChar>?,
    _ valuePtr: UnsafePointer<CChar>?
) -> Bool {
    guard let a = accountPtr,
          let p = valuePtr,
          let data = String(cString: p).data(using: .utf8) else { return false }
    let account = String(cString: a)
    guard !account.isEmpty else { return false }
    let baseQuery: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: macKeychainService,
        kSecAttrAccount as String: account,
        kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
    ]
    var addQuery = baseQuery
    addQuery[kSecValueData as String] = data
    addQuery[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
    let addStatus = SecItemAdd(addQuery as CFDictionary, nil)
    if addStatus == errSecSuccess {
        return true
    }
    if addStatus == errSecDuplicateItem {
        let updateAttrs: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        ]
        return SecItemUpdate(baseQuery as CFDictionary, updateAttrs as CFDictionary) == errSecSuccess
    }
    return false
}

@_cdecl("seraph_mac_keychain_load_account")
public func seraph_mac_keychain_load_account(_ accountPtr: UnsafePointer<CChar>?) -> UnsafeMutablePointer<CChar>? {
    guard let a = accountPtr else { return nil }
    let account = String(cString: a)
    guard !account.isEmpty else { return nil }
    let query: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: macKeychainService,
        kSecAttrAccount as String: account,
        kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
        kSecReturnData as String: true,
        kSecMatchLimit as String: kSecMatchLimitOne,
    ]
    var item: CFTypeRef?
    guard SecItemCopyMatching(query as CFDictionary, &item) == errSecSuccess,
          let data = item as? Data,
          let str = String(data: data, encoding: .utf8) else { return nil }
    return strdup(str)
}

@_cdecl("seraph_mac_keychain_delete_account")
public func seraph_mac_keychain_delete_account(_ accountPtr: UnsafePointer<CChar>?) -> Bool {
    guard let a = accountPtr else { return false }
    let account = String(cString: a)
    guard !account.isEmpty else { return false }
    let query: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: macKeychainService,
        kSecAttrAccount as String: account,
        kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
    ]
    let status = SecItemDelete(query as CFDictionary)
    return status == errSecSuccess || status == errSecItemNotFound
}
