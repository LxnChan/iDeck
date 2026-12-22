#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Run production refresh, session, and Keychain logic against deterministic stand-ins."""
from pathlib import Path
import argparse
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app/Madeira"
parser = argparse.ArgumentParser()
parser.add_argument("--require-swift", action="store_true")
args = parser.parse_args()


def block(source, signature):
    start = source.index(signature)
    end = source.index("\n    }", start) + len("\n    }")
    return source[start:end]


model = (APP / "SteamOwnedLibrary.swift").read_text(encoding="utf-8")
session = (APP / "SwiftSteam/Core/SteamSession.swift").read_text(encoding="utf-8")
store = (APP / "SwiftSteam/Auth/SteamTokenStore.swift").read_text(encoding="utf-8")
profile = (APP / "Library.swift").read_text(encoding="utf-8")
assert "updateTokens(expectedRefreshToken: credentials.refresh" in profile
assert "deleteKeychainItem()" not in block(store, "private func saveLocked(")
assert "returning: acc.messages" not in block(session, "func sendAndWaitPICS(")

swift = shutil.which("swiftc")
if not swift:
    if args.require_swift:
        raise SystemExit("swiftc is required for Steam refresh regression tests")
    print("PASS: refresh source integration; SKIP: compiled checks run in macOS CI")
    raise SystemExit(0)

MODEL_DRIVER = r'''
import Foundation
@MainActor enum SteamSignIn {
    static var isSignedIn = true
    static var accountName: String? = "one"
}
enum SteamLog { static func event(_ text: String) {} }
struct Info {
    var id: Int
    var name: String { "Game \(id)" }
    var installableOnWindows = true
}
struct SteamOwnedGame { var id: Int; var name: String; init(_ info: Info) { id = info.id; name = info.name } }
@MainActor final class Session {
    var closes = 0
    func disconnectGracefully() async { closes += 1 }
    func reconnectIfAuthenticated() async { closes += 1 }
    func logoff() {}
}
@MainActor final class Fetcher {
    var calls = 0
    var pending: CheckedContinuation<[Info], Error>?
    func fetchOwnedApps() async throws -> [Info] {
        calls += 1
        return try await withCheckedThrowingContinuation { pending = $0 }
    }
    func finish(_ ids: [Int]) { let p = pending; pending = nil; p!.resume(returning: ids.map { Info(id: $0) }) }
    func fail() { let p = pending; pending = nil; p!.resume(throwing: NSError(domain: "old-sign-in", code: 15)) }
}
@MainActor final class Model {
    static var enabled = true
    var signedIn = true, signInRejected = false, refreshing = false, inSession = false
    var refreshRequested = false, resetConnectionForSignIn = false
    var signInGeneration = UUID()
    var error: String?
    var cachedAccount: String? = "one"
    var owned: [SteamOwnedGame] = []
    var libraryUpdated: Date?
    var playtime: [Int: Int] = [:], downloads: [Int: Int] = [:]
    let session = Session(), fetcher = Fetcher()
    var writes = 0
    static func accountKey(_ name: String?) -> String? { name }
    func clearCaches() { cachedAccount = nil }
    func pause(_ id: Int) {}
    func writeCache() { writes += 1 }
    func refreshPlaytime() async {}
    func handleSessionError(_ error: Error, context: String, report: Bool) { self.error = "failed"; signInRejected = true }
    SIGN_IN_CHANGED
    REFRESH_LIBRARY
}
@MainActor func wait(_ check: () -> Bool) async throws {
    for _ in 0..<1000 {
        if check() { return }
        try await Task.sleep(nanoseconds: 1_000_000)
    }
    preconditionFailure("fixture did not advance")
}
@main struct Checks {
    @MainActor static func main() async throws {
        let model = Model()
        let first = Task { await model.refreshLibrary() }
        try await wait { model.fetcher.calls == 1 }
        await model.refreshLibrary()
        await model.refreshLibrary()
        model.fetcher.finish([1])
        try await wait { model.fetcher.calls == 2 }
        precondition(model.refreshing)
        model.fetcher.finish([1, 4150720])
        await first.value
        precondition(model.owned.map(\.id) == [1, 4150720] && model.fetcher.calls == 2)
        precondition(!model.refreshing && model.session.closes == 2)

        // Same account, no rejection flag: new credentials still require a refresh.
        model.error = "old rejection"
        model.signInChanged()
        try await wait { model.fetcher.calls == 3 }
        precondition(model.error == nil && model.session.closes == 3)
        model.fetcher.finish([1, 2])
        try await wait { !model.refreshing }
        precondition(model.owned.map(\.id) == [1, 2])

        // An old-account response may arrive after a new sign-in.
        let old = Task { await model.refreshLibrary() }
        try await wait { model.fetcher.calls == 4 }
        SteamSignIn.accountName = "two"
        model.signInChanged()
        try await Task.sleep(nanoseconds: 5_000_000)
        model.fetcher.finish([999])
        try await wait { model.fetcher.calls == 5 }
        precondition(model.owned.isEmpty && model.writes == 3)
        model.fetcher.finish([3])
        await old.value
        precondition(model.owned.map(\.id) == [3] && model.cachedAccount == "two")

        // An old rejection must not invalidate the replacement credentials.
        let failing = Task { await model.refreshLibrary() }
        try await wait { model.fetcher.calls == 6 }
        model.signInChanged()
        try await Task.sleep(nanoseconds: 5_000_000)
        model.fetcher.fail()
        try await wait { model.fetcher.calls == 7 }
        precondition(!model.signInRejected && model.error == nil)
        model.fetcher.finish([3, 4])
        await failing.value
        precondition(model.owned.count == 2 && !model.refreshing)
        print("PASS: coalesced refreshes, same-account reauthentication, and stale result/rejection isolation")
    }
}
'''
MODEL_DRIVER = MODEL_DRIVER.replace("SIGN_IN_CHANGED", block(model, "private func signInChanged()").replace("private func", "func", 1))
MODEL_DRIVER = MODEL_DRIVER.replace("REFRESH_LIBRARY", block(model, "func refreshLibrary("))

STORE_DRIVER = r'''
import Foundation
let kSecClass = "class", kSecClassGenericPassword = "password", kSecAttrService = "service"
let kSecAttrAccount = "account", kSecValueData = "data", kSecAttrAccessible = "accessible"
let kSecAttrAccessibleWhenUnlockedThisDeviceOnly = "device", kSecReturnData = "return", kSecMatchLimit = "limit"
let kSecMatchLimitOne = "one"
let errSecSuccess: Int32 = 0, errSecItemNotFound: Int32 = -1
nonisolated(unsafe) var database: Data?
nonisolated(unsafe) var failUpdate = false
func SecItemUpdate(_ query: [String: Any], _ values: [String: Any]) -> Int32 {
    if failUpdate { return -2 }
    guard database != nil else { return errSecItemNotFound }
    database = values[kSecValueData] as? Data; return errSecSuccess
}
func SecItemAdd(_ query: [String: Any], _ result: UnsafeMutablePointer<AnyObject?>?) -> Int32 {
    database = query[kSecValueData] as? Data; return errSecSuccess
}
func SecItemCopyMatching(_ query: [String: Any], _ result: UnsafeMutablePointer<AnyObject?>) -> Int32 {
    guard let database else { return errSecItemNotFound }
    result.pointee = database as NSData; return errSecSuccess
}
func SecItemDelete(_ query: [String: Any]) -> Int32 { database = nil; return errSecSuccess }
enum SteamLog { static func trace(_ text: @autoclosure () -> String) {} }
TOKEN_STORE
@main struct Checks {
    static func main() {
        let store = SteamTokenStore()
        store.saveTokens(accountName: "one", refreshToken: "old", accessToken: "a", steamID: 1)
        store.saveTokens(accountName: "one", refreshToken: "new", accessToken: "b", steamID: 1)
        store.updateTokens(expectedRefreshToken: "old", accessToken: "late", refreshToken: "stale", steamID: 1)
        precondition(store.loadTokens()?.refreshToken == "new")
        precondition(store.loadTokens()?.accessToken == "b")
        store.updateTokens(expectedRefreshToken: "new", accessToken: "fresh", refreshToken: nil, steamID: 1)
        precondition(store.loadTokens()?.accessToken == "fresh")
        failUpdate = true
        store.saveTokens(accountName: "two", refreshToken: "failed", accessToken: "c", steamID: 2)
        precondition(store.loadTokens()?.refreshToken == "new")
        failUpdate = false
        store.clearTokens()
        store.updateTokens(expectedRefreshToken: "new", accessToken: "late", refreshToken: "resurrected", steamID: 1)
        precondition(store.loadTokens() == nil)
        print("PASS: stale profile renewal cannot replace a sign-in; failed writes preserve credentials; sign-out stays signed out")
    }
}
'''
STORE_DRIVER = STORE_DRIVER.replace("TOKEN_STORE", store.replace("import Security", "").replace("as CFDictionary", "as [String: Any]"))

SESSION_DRIVER = r'''
import Foundation
import Observation
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif
extension Data { func gunzip(expectedSize: Int) -> Data? { nil } }
@MainActor enum SteamSignIn {
    static var token = "old"
    static func credentialsForDock() -> (accountName: String, refreshToken: String)? { ("fixture", token) }
}
enum SteamLog { static func trace(_ text: @autoclosure () -> String) {} }
enum SteamDevice { static let name = "fixture" }
final class CMServerList {}
actor SteamConnection {
    nonisolated(unsafe) static var latest: SteamConnection?
    var isConnected = false
    var logons = 0
    var tokens: [String] = []
    var delay: UInt64 = 1_000_000
    var code: UInt32 = 1
    var messageHandler: (@Sendable (Data) -> Void)?
    init() { Self.latest = self }
    func setMessageHandler(_ handler: @escaping @Sendable (Data) -> Void) { messageHandler = handler }
    func setDisconnectHandler(_ handler: @escaping @Sendable (Error?) -> Void) {}
    func connect() async throws { try await Task.sleep(nanoseconds: 1_000_000); isConnected = true }
    func reconnect() async throws { try await connect() }
    func disconnect() { isConnected = false }
    func configure(delay: UInt64, code: UInt32 = 1) { self.delay = delay; self.code = code }
    func send(_ data: Data) async throws {
        guard isConnected else { throw SteamError.disconnected }
        let message = try SteamMessageCodec.decode(data)
        if message.eMsg == .clientLogon {
            logons += 1
            var decoder = ProtobufDecoder(message.body)
            while let field = try decoder.readTag() {
                if field.fieldNumber == 108 { tokens.append(try decoder.readString()) }
                else { try decoder.skip(wireType: field.wireType) }
            }
            var response = ProtobufEncoder()
            response.writeUInt32(fieldNumber: 1, value: code)
            if code == 15 { response.writeUInt32(fieldNumber: 10, value: 42) }
            let body = response.data, pause = delay
            Task {
                try await Task.sleep(nanoseconds: pause)
                push(.clientLogonResponse, body: body)
            }
        } else if message.eMsg == .clientPICSProductInfoRequest {
            var response = ProtobufEncoder(); response.writeBool(fieldNumber: 6, value: true)
            push(.clientPICSProductInfoResponse, body: response.data, job: message.header.jobidSource)
        }
    }
    func push(_ type: EMsg, body: Data, job: UInt64 = .max) {
        var header = CMsgProtoBufHeader(); header.steamid = 1; header.clientSessionid = 1; header.jobidTarget = job
        messageHandler?(SteamMessageCodec.encode(eMsg: type, header: header, body: body))
    }
}
SESSION_SOURCES
@main struct Checks {
    @MainActor static func main() async throws {
        precondition(EMsg.clientLogOff.rawValue == 706 && EMsg.clientLoggedOff.rawValue == 757)
        precondition(EMsg.clientHello.rawValue == 9805 && EMsg.clientLogonResponse.rawValue == 751)
        precondition(EMsg.serviceMethodCallFromClientNonAuthed.rawValue == 9804)
        let samplePayload = Data(#"{"sub":"secret-id","iat":1000,"exp":2000,"aud":["client","renew","private-claim"]}"#.utf8)
            .base64EncodedString().replacingOccurrences(of: "=", with: "")
            .replacingOccurrences(of: "+", with: "-").replacingOccurrences(of: "/", with: "_")
        let metadata = SteamSession.tokenMetadata(for: "hdr." + samplePayload + ".sig", now: Date(timeIntervalSince1970: 1200))
        precondition(metadata == "jwt=1 iat-age-s=200 exp-left-s=800 lifetime-s=1000 aud=client,renew")
        precondition(!metadata.contains("secret-id") && !metadata.contains("private-claim"))
        let session = SteamSession(), transport = SteamConnection.latest!
        await transport.configure(delay: 30_000_000)
        async let a: Void = session.ensureConnected()
        try await Task.sleep(nanoseconds: 5_000_000)
        async let b: Void = session.ensureConnected()
        try await a; try await b
        let count = await transport.logons
        precondition(count == 1 && session.connectionState == .authenticated)

        // The first successful logon's timeout fires while the next logon waits.
        try await Task.sleep(nanoseconds: 40_000_000)
        await session.disconnectGracefully()
        SteamSignIn.token = "new"
        await transport.configure(delay: 70_000_000)
        try await session.ensureConnected()
        precondition(session.connectionState == .authenticated)
        let tokens = await transport.tokens
        precondition(tokens == ["old", "new"])

        // Partial PICS must fail, preserving the caller's cached library.
        do {
            _ = try await session.sendAndWaitPICS(eMsg: .clientPICSProductInfoRequest, body: Data(), timeout: 0.01)
            preconditionFailure("partial PICS accepted")
        } catch SteamError.connectionTimeout {}
        await session.disconnectGracefully()

        // Rejection closes the old transport, records non-secret diagnostics, and replacement credentials reconnect.
        await transport.configure(delay: 1_000_000, code: 15)
        do { try await session.ensureConnected(); preconditionFailure("rejection accepted") }
        catch SteamError.logonDenied(15) {}
        precondition(session.lastLogonDiagnostic?.contains("extended=42") == true)
        precondition(session.lastLogonDiagnostic?.contains("jwt=0") == true)
        let connected = await transport.isConnected
        precondition(!connected)
        await transport.configure(delay: 1_000_000)
        try await session.ensureConnected()
        precondition(session.lastLogonDiagnostic == nil)
        await session.disconnectGracefully()
        print("PASS: one login for concurrent callers, old timeout isolation, partial PICS rejection, and reconnect after code 15")
    }
}
'''
parts = [(APP / ("SwiftSteam/Core/" + name)).read_text(encoding="utf-8") for name in ["SteamProtocol.swift", "SteamError.swift", "SteamMessageCodec.swift", "SteamCMSession.swift", "LicenseListBox.swift"]]
parts.append((APP / "SwiftSteam/Proto/SteamProtoMessages.swift").read_text(encoding="utf-8"))
# Accelerate the actual timeout, keeping the relative order deterministic.
parts.append(session.split("// MARK: - Data Extensions")[0].replace("20_000_000_000", "120_000_000"))
SESSION_DRIVER = SESSION_DRIVER.replace("SESSION_SOURCES", "\n".join(parts))

with tempfile.TemporaryDirectory(prefix="ideck-steam-refresh-") as temporary:
    directory = Path(temporary)
    for name, source in [("model", MODEL_DRIVER), ("store", STORE_DRIVER), ("session", SESSION_DRIVER)]:
        path = directory / (name + ".swift")
        path.write_text(source, encoding="utf-8")
        executable = directory / name
        subprocess.run([swift, "-parse-as-library", "-swift-version", "5", str(path), "-o", str(executable)], check=True)
        subprocess.run([str(executable)], check=True, timeout=15)
