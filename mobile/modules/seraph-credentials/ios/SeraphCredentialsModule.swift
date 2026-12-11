import ExpoModulesCore
import Foundation
import Security

public final class SeraphCredentialsModule: Module {
  private var query: [String: Any] {
    [
      kSecClass as String: kSecClassGenericPassword,
      kSecAttrService as String: Bundle.main.bundleIdentifier ?? "quest.seraph.coach",
      kSecAttrAccount as String: "coach-pairing",
      kSecAttrSynchronizable as String: false
    ]
  }

  public func definition() -> ModuleDefinition {
    Name("SeraphCredentials")

    Function("newID") { UUID().uuidString.lowercased() }

    Function("load") { () throws -> String? in
      var lookup = self.query
      lookup[kSecReturnData as String] = true
      lookup[kSecMatchLimit as String] = kSecMatchLimitOne
      var item: CFTypeRef?
      let status = SecItemCopyMatching(lookup as CFDictionary, &item)
      if status == errSecItemNotFound { return nil }
      try self.requireSuccess(status)
      return (item as? Data).flatMap { String(data: $0, encoding: .utf8) }
    }

    Function("save") { (value: String) throws -> Void in
      let data = Data(value.utf8)
      var item = self.query
      item[kSecValueData as String] = data
      item[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
      let status = SecItemAdd(item as CFDictionary, nil)
      if status == errSecDuplicateItem {
        let changes: [String: Any] = [
          kSecValueData as String: data,
          kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        ]
        try self.requireSuccess(SecItemUpdate(self.query as CFDictionary, changes as CFDictionary))
      } else {
        try self.requireSuccess(status)
      }
    }

    Function("remove") { () throws -> Void in
      let status = SecItemDelete(self.query as CFDictionary)
      if status != errSecItemNotFound { try self.requireSuccess(status) }
    }
  }

  private func requireSuccess(_ status: OSStatus) throws {
    guard status == errSecSuccess else {
      throw NSError(domain: "SeraphCredentials", code: Int(status))
    }
  }
}
