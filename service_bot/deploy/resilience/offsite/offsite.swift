// Build and sign once on the owner's Mac. Standard output is binary for open.
import Foundation
import CryptoKit
import Security

typealias PrivateKey = Curve25519.KeyAgreement.PrivateKey
enum ArchiveError: Error { case usage, terminal, malformed, missing, keychain(OSStatus) }
let magic = Data("FAMOFF01".utf8)
let limit = 128 * 1024 * 1024

#if !SYNTHETIC_TEST
func recipient(create: Bool) throws -> PrivateKey {
    let identity: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: "Family.Yandex.Mac.offsite.v1",
        kSecAttrAccount as String: "Family-X25519-01",
        kSecAttrSynchronizable as String: false
    ]
    var query = identity
    query[kSecReturnData as String] = true
    query[kSecMatchLimit as String] = kSecMatchLimitOne
    var result: CFTypeRef?
    let status = SecItemCopyMatching(query as CFDictionary, &result)
    if status == errSecSuccess {
        guard let data = result as? Data else { throw ArchiveError.malformed }
        return try PrivateKey(rawRepresentation: data)
    }
    guard status == errSecItemNotFound else { throw ArchiveError.keychain(status) }
    guard create else { throw ArchiveError.missing }
    var add = identity
    let key = PrivateKey()
    add[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
    add[kSecValueData as String] = key.rawRepresentation
    let added = SecItemAdd(add as CFDictionary, nil)
    if added != errSecSuccess && added != errSecDuplicateItem {
        throw ArchiveError.keychain(added)
    }
    // Re-read rather than trusting that the key is stored and accessible.
    return try recipient(create: false)
}
#endif

func decrypt(_ recipient: PrivateKey) throws {
    guard isatty(STDIN_FILENO) == 0, isatty(STDOUT_FILENO) == 0 else {
        throw ArchiveError.terminal
    }
    var packet = Data()
    while let chunk = try FileHandle.standardInput.read(upToCount: 65536), !chunk.isEmpty {
        guard packet.count + chunk.count <= limit else { throw ArchiveError.malformed }
        packet.append(chunk)
    }
    guard packet.count > 100, packet.prefix(8) == magic else { throw ArchiveError.malformed }
    let sender = try Curve25519.KeyAgreement.PublicKey(rawRepresentation: packet[8..<40])
    let shared = try recipient.sharedSecretFromKeyAgreement(with: sender)
    let info = magic + recipient.publicKey.rawRepresentation + sender.rawRepresentation
    let key = shared.hkdfDerivedSymmetricKey(
        using: SHA256.self, salt: packet[40..<72], sharedInfo: info, outputByteCount: 32
    )
    let box = try AES.GCM.SealedBox(combined: packet.dropFirst(72))
    let archive = try AES.GCM.open(box, using: key, authenticating: packet.prefix(84))
    guard archive.starts(with: [0x1f,0x8b]) else { throw ArchiveError.malformed }
    try FileHandle.standardOutput.write(contentsOf: archive)
}

func printRecipient(_ key: PrivateKey) throws {
    let data = key.publicKey.rawRepresentation.base64EncodedString() + "\n"
    try FileHandle.standardOutput.write(contentsOf: Data(data.utf8))
}

do {
    #if SYNTHETIC_TEST
    // Test build uses no Keychain calls. Only the public part leaves this process.
    let test = PrivateKey()
    try printRecipient(test)
    try decrypt(test)
    #else
    guard CommandLine.arguments.count == 2 else { throw ArchiveError.usage }
    switch CommandLine.arguments[1] {
    case "init": try printRecipient(recipient(create: true))
    case "public": try printRecipient(recipient(create: false))
    case "open": try decrypt(recipient(create: false))
    default: throw ArchiveError.usage
    }
    #endif
} catch {
    let msg: String
    switch error {
    case ArchiveError.usage: msg = "Use init, public or open."
    case ArchiveError.terminal: msg = "Supply binary input and redirect output to a pipe or protected file."
    case ArchiveError.keychain(let status): msg = "Keychain access error (\(status))."
    case ArchiveError.missing: msg = "No matching private key in this Mac's Keychain."
    default: msg = "Invalid archive or recipient. Decryption failed."
    }
    FileHandle.standardError.write(Data((msg + "\n").utf8))
    exit(1)
}
