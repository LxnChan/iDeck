#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Exercise profile transport, fallback, cancellation, and account-isolated caching."""
from pathlib import Path
import argparse
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
parser = argparse.ArgumentParser()
parser.add_argument('--require-swift', action='store_true')
args = parser.parse_args()
source = ROOT / 'app/Madeira/SteamAccountProfile.swift'
driver = r'''
import Foundation

func require(_ value: Bool, _ message: String) { precondition(value, message) }
let user: UInt64 = 76561198000000000
let other: UInt64 = 76561198000000001
func jwt(_ id: UInt64) -> String {
    "header." + Data("{\"sub\":\"\(id)\"}".utf8).base64EncodedString().replacingOccurrences(of: "=", with: "") + ".signature"
}
func summary(_ id: UInt64) -> Data {
    Data("{\"response\":{\"players\":[{\"steamid\":\"\(id)\",\"personaname\":\"Player\",\"avatarfull\":\"https://avatars.steamstatic.com/profile_full.jpg\"}]}}".utf8)
}
actor Server {
    var requests: [URLRequest] = []
    var unavailable = false
    var wrongAccount = false
    var renewEResult: String?
    func configure(unavailable: Bool = false, wrongAccount: Bool = false, renewEResult: String? = nil) {
        self.unavailable = unavailable; self.wrongAccount = wrongAccount; self.renewEResult = renewEResult; requests = []
    }
    func fetch(_ request: URLRequest) throws -> (Data, URLResponse) {
        requests.append(request)
        let url = request.url!
        let status = unavailable ? 503 : 200
        let data: Data
        var headers: [String: String]? = nil
        if url.path.contains("GenerateAccessTokenForApp") {
            if let renewEResult {
                headers = ["x-eresult": renewEResult]
                data = Data("{\"response\":{}}".utf8)
            } else {
                data = Data("{\"response\":{\"access_token\":\"\(jwt(user))\"}}".utf8)
            }
        } else if url.host == "api.steampowered.com" {
            data = summary(wrongAccount ? other : user)
        } else if url.host == "steamcommunity.com" {
            data = Data("<profile><steamID64> \(user)\n</steamID64><steamID><![CDATA[Player & Friends]]></steamID><avatarFull>\nhttps://avatars.akamai.steamstatic.com/profile_full.jpg\n</avatarFull></profile>".utf8)
        } else {
            data = Data([1, 2, 3])
        }
        return (data, HTTPURLResponse(url: url, statusCode: status, httpVersion: nil, headerFields: headers)!)
    }
}
@main struct Checks {
    static func main() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let loader = SteamProfileLoader(directory: root)
        let server = Server()
        let fetch: SteamProfileLoader.Fetch = { try await server.fetch($0) }
        let prepare: @Sendable (Data) async -> Data? = { $0 }
        let result = try await loader.refresh(steamID: user, accessToken: "synthetic-access", fetch: fetch, prepareImage: prepare)
        require(result.profile.name == "Player" && result.isFresh, "OAuth summary produces a fresh avatar")
        var requests = await server.requests
        require(requests.count == 2, "API summary and CDN image, without Steam Community")
        require(requests[0].url?.host == "api.steampowered.com", "credentials go only to the official API")
        require(requests[1].url?.query == nil && requests[1].httpBody == nil, "CDN requests contain no token")
        let saved = try Data(contentsOf: root.appendingPathComponent("\(user).json"))
        require(!String(decoding: saved, as: UTF8.self).contains("synthetic-access"), "disk cache contains no credential")
        let restarted = SteamProfileLoader(directory: root)
        let cached = await restarted.cached(user)
        require(cached?.image == result.image && cached?.profile.name == "Player", "avatar survives app/model recreation")
        let different = await restarted.cached(other)
        require(different == nil, "another account cannot receive this avatar")

        await server.configure(unavailable: true)
        do {
            _ = try await loader.refresh(steamID: user, accessToken: "x", fetch: fetch, prepareImage: prepare)
            preconditionFailure("unavailable endpoints must fail")
        } catch let failure as SteamProfileFailure {
            require(failure.summary == "summary:http-503,xml:http-503", "failure records sanitized stage statuses")
        }
        await server.configure(unavailable: true, renewEResult: "15")
        do {
            _ = try await loader.refresh(steamID: user, accessToken: "", refreshToken: "secret-refresh", fetch: fetch, prepareImage: prepare)
            preconditionFailure("rejected renewal with unavailable XML must fail")
        } catch let failure as SteamProfileFailure {
            require(failure.summary == "renew:eresult-15,xml:http-503" && !failure.summary.contains("secret-refresh"),
                    "renewal x-eresult is surfaced without leaking tokens")
        }
        let retained = await loader.cached(user)
        require(retained?.updated == result.updated, "network failures preserve cached avatar")

        await server.configure(wrongAccount: true)
        let fallback = try await loader.refresh(steamID: user, accessToken: "x", fetch: fetch, prepareImage: prepare)
        require(fallback.profile.name == "Player & Friends", "wrong-account API response falls back to identity-checked XML")
        requests = await server.requests
        require(requests.count == 3 && requests[1].url?.host == "steamcommunity.com", "fallback is used only when needed")
        require(requests[1].url?.query == "xml=1", "public fallback has no credential")

        await server.configure()
        let renewedBox = NSLock()
        nonisolated(unsafe) var renewedAccess: String?
        _ = try await loader.refresh(steamID: user, accessToken: "", refreshToken: "synthetic-refresh", fetch: fetch, prepareImage: prepare) { access, _ in
            renewedBox.lock(); renewedAccess = access; renewedBox.unlock()
        }
        requests = await server.requests
        require(requests.count == 3 && requests[0].httpMethod == "POST", "expired access token can be renewed")
        require(requests[0].url?.query == nil, "refresh token stays in the official API POST body")
        let renewBody = String(data: requests[0].httpBody!, encoding: .utf8)!
        require(renewBody.contains("refresh_token=synthetic%2Drefresh") && renewBody.contains("renewal_type=0"),
                "refresh body is encoded and disables refresh-token rotation")
        require(renewedAccess == jwt(user), "renewed access token is reported back for storage")
        require(requests[1].url?.query?.contains("access_token=") == true, "summary uses the renewed access token")

        let beforeInvalidImage = await loader.cached(user)
        do {
            _ = try await loader.refresh(steamID: user, accessToken: "x", fetch: fetch, prepareImage: { _ in nil })
            preconditionFailure("undecodable images must fail")
        } catch {}
        let afterInvalidImage = await loader.cached(user)
        require(beforeInvalidImage?.updated == afterInvalidImage?.updated, "invalid image responses preserve the cached avatar")

        do {
            _ = try await loader.refresh(steamID: other, accessToken: "x", fetch: fetch, prepareImage: { _ in nil })
            preconditionFailure("mismatched metadata must fail")
        } catch {}
        require(!FileManager.default.fileExists(atPath: root.appendingPathComponent("\(other).json").path), "failed loads never create another account's cache")
        require(SteamSettingsProfile.summary(summary(other), steamID: user) == nil, "summary identity is checked")
        for host in ["steamstatic.com.evil.example", "evil.example"] {
            require(SteamSettingsProfile.trustedAvatar("https://\(host)/avatar.jpg") == nil, "foreign avatar hosts rejected")
        }
        require(SteamSettingsProfile.trustedAvatar("http://avatars.steamstatic.com/a.jpg") == nil, "insecure CDN rejected")

        await server.configure()
        let canceled = Task {
            try await Task.sleep(nanoseconds: 1_000_000_000)
            return try await loader.refresh(steamID: user, accessToken: "x", fetch: fetch, prepareImage: prepare)
        }
        canceled.cancel()
        do { _ = try await canceled.value; preconditionFailure("cancellation must propagate") } catch {}
        let noRequests = await server.requests
        require(noRequests.isEmpty, "canceled work starts no request")
        print("PASS: API profiles, token renewal, public fallback, cache persistence/isolation, failure retention, and cancellation")
    }
}
'''

swift = shutil.which('swiftc')
if not swift:
    if args.require_swift:
        raise SystemExit('swiftc is required for profile regression checks')
    print('SKIP: Swift profile checks run in macOS CI')
else:
    with tempfile.TemporaryDirectory(prefix='ideck-profile-') as folder:
        folder = Path(folder)
        test = folder / 'Checks.swift'
        test.write_text(driver, encoding='utf-8')
        binary = folder / 'checks'
        subprocess.run([swift, '-parse-as-library', '-swift-version', '5', str(source), str(test), '-o', str(binary)], check=True)
        subprocess.run([str(binary)], check=True, timeout=30)
