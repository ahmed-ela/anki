import CryptoKit
import Foundation
import Security
import UIKit

/// The browser sees only the challenge. The app keeps the verifier in Keychain
/// while iOS switches to the browser, including if iOS terminates the app.
struct GoogleLogin: Codable {
  static let callback = "com.ahmedelamin.donkie:/google"
  let verifier: String
  let state: String
  let created: Date

  static func random() throws -> Data {
    var bytes = [UInt8](repeating: 0, count: 32)
    guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else {
      throw PracticeError("Couldn’t start a secure sign-in.")
    }
    return Data(bytes)
  }
  static func encode(_ data: Data) -> String {
    data.base64EncodedString().replacingOccurrences(of: "+", with: "-")
      .replacingOccurrences(of: "/", with: "_").replacingOccurrences(of: "=", with: "")
  }

  @MainActor static func start() async throws {
    let flow = try GoogleLogin(verifier: encode(random()), state: encode(random()), created: Date())
    try SecureItem.save(JSONEncoder().encode(flow), account: "google-login")
    var url = URLComponents(string: SyncStore.defaultServer + "/auth/google/start")!
    let challenge = encode(Data(SHA256.hash(data: Data(flow.verifier.utf8))))
    url.queryItems = [
      URLQueryItem(name: "callback", value: callback),
      URLQueryItem(name: "state", value: flow.state),
      URLQueryItem(name: "challenge", value: challenge),
    ]
    guard let address = url.url, await UIApplication.shared.open(address) else {
      throw PracticeError("Couldn’t open your browser.")
    }
  }
  static func finish(_ callbackURL: URL) throws -> [String: String] {
    guard callbackURL.scheme == "com.ahmedelamin.donkie", callbackURL.host == nil,
      callbackURL.path == "/google",
      let raw = try SecureItem.load(account: "google-login")
    else { throw PracticeError("Start Google sign-in from donkie.") }
    let flow = try JSONDecoder().decode(Self.self, from: raw)
    let params = URLComponents(url: callbackURL, resolvingAgainstBaseURL: false)?.queryItems ?? []
    guard Date().timeIntervalSince(flow.created) < 600,
      params.filter({ $0.name == "state" }).map(\.value) == [flow.state]
    else {
      throw PracticeError("This sign-in expired or belongs to another device.")
    }
    guard let code = params.first(where: { $0.name == "code" })?.value else {
      throw PracticeError("Google sign-in was cancelled.")
    }
    return ["verifier": flow.verifier, "code": code]
  }
}

enum SecureItem {
  static func query(_ account: String) -> [String: Any] {
    [
      kSecClass as String: kSecClassGenericPassword,
      kSecAttrService as String: "donkie.practice.sync", kSecAttrAccount as String: account,
    ]
  }
  static func load(account: String) throws -> Data? {
    var attributes = query(account)
    attributes[kSecReturnData as String] = true
    var item: CFTypeRef?
    let status = SecItemCopyMatching(attributes as CFDictionary, &item)
    if status == errSecItemNotFound { return nil }
    guard status == errSecSuccess, let data = item as? Data else {
      throw PracticeError("Unlock the phone to access your account.")
    }
    return data
  }
  static func save(_ data: Data, account: String) throws {
    var attributes = query(account)
    attributes[kSecValueData as String] = data
    attributes[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
    let result = SecItemAdd(attributes as CFDictionary, nil)
    if result == errSecSuccess { return }
    guard result == errSecDuplicateItem,
      SecItemUpdate(query(account) as CFDictionary, [kSecValueData as String: data] as CFDictionary)
        == errSecSuccess
    else { throw PracticeError("Couldn’t save the account to Keychain.") }
  }
  static func remove(account: String) throws {
    let result = SecItemDelete(query(account) as CFDictionary)
    guard result == errSecSuccess || result == errSecItemNotFound else {
      throw PracticeError("Couldn’t sign out on this device.")
    }
  }
}
