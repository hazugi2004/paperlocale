import Foundation
import Security

protocol OpenAIKeyStoring {
    func load() throws -> String?
    func save(_ key: String) throws
    func remove() throws
}

struct OpenAIKeychain: OpenAIKeyStoring {
    private struct KeychainError: Error { let status: OSStatus }

    // 发行版沿用固定服务和账号，密钥保存在 macOS 钥匙串中。这个条目只供官方 OpenAI API 使用。
    private var identity: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: "io.github.hazugi2004.paperlocale",
         kSecAttrAccount as String: "openai-api"]
    }

    func load() throws -> String? {
        var query = identity
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess else { throw KeychainError(status: status) }
        guard let data = item as? Data, let key = String(data: data, encoding: .utf8) else {
            throw KeychainError(status: errSecDecode)
        }
        return key
    }

    func save(_ key: String) throws {
        let data = Data(key.utf8)
        let query = identity
        var item = query
        item[kSecValueData as String] = data
        let added = SecItemAdd(item as CFDictionary, nil)
        let values = [kSecValueData as String: data]
        let status = added == errSecDuplicateItem
            ? SecItemUpdate(query as CFDictionary, values as CFDictionary) : added
        guard status == errSecSuccess else { throw KeychainError(status: status) }
    }

    func remove() throws {
        let status = SecItemDelete(identity as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw KeychainError(status: status)
        }
    }
}
