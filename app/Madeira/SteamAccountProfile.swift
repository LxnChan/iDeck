// SPDX-License-Identifier: GPL-3.0-or-later
// Madeira Converter Exception: see LICENSE-EXCEPTION.md

import Foundation

struct SteamSettingsProfile: Codable, Sendable {
    let name: String
    let avatarURL: URL?

    static func steamID(refreshToken: String) -> UInt64? {
        let parts = refreshToken.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 3, parts[1].utf8.count <= 8192 else { return nil }
        var payload = String(parts[1]).replacingOccurrences(of: "-", with: "+").replacingOccurrences(of: "_", with: "/")
        payload += String(repeating: "=", count: (4 - payload.count % 4) % 4)
        guard let data = Data(base64Encoded: payload),
              let claims = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let subject = claims["sub"] as? String, let id = UInt64(subject), id > 0 else { return nil }
        return id
    }

    static func trustedAvatar(_ text: String?) -> URL? {
        guard let text, let url = URL(string: text.trimmingCharacters(in: .whitespacesAndNewlines)),
              url.scheme == "https", url.user == nil, url.password == nil, let host = url.host?.lowercased(),
              host.hasSuffix(".steamstatic.com") || host == "steamcdn-a.akamaihd.net" else { return nil }
        return url
    }

    /// Fetch account summaries through the API independently of Steam Community.
    static func summary(_ data: Data, steamID: UInt64) -> Self? {
        guard data.count <= 256 * 1024,
              let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        let response = root["response"] as? [String: Any] ?? root
        guard let players = response["players"] as? [[String: Any]],
              let player = players.first(where: { ($0["steamid"] as? String) == String(steamID) }),
              let name = player["personaname"] as? String, !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
        return Self(name: name, avatarURL: trustedAvatar(player["avatarfull"] as? String))
    }

    static func parse(_ data: Data, steamID: UInt64) -> Self? {
        guard data.count <= 256 * 1024 else { return nil }
        let fields = ProfileXML()
        let parser = XMLParser(data: data)
        parser.shouldResolveExternalEntities = false
        parser.delegate = fields
        guard parser.parse(), fields.values["steamID64"]?.trimmingCharacters(in: .whitespacesAndNewlines) == String(steamID) else { return nil }
        let name = (fields.values["steamID"] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty else { return nil }
        return Self(name: name, avatarURL: trustedAvatar(fields.values["avatarFull"]))
    }

    private final class ProfileXML: NSObject, XMLParserDelegate {
        var values: [String: String] = [:]
        private var path: [String] = []
        func parser(_ parser: XMLParser, didStartElement elementName: String, namespaceURI: String?,
                    qualifiedName qName: String?, attributes attributeDict: [String: String] = [:]) {
            path.append(elementName)
        }
        func parser(_ parser: XMLParser, didEndElement elementName: String, namespaceURI: String?, qualifiedName qName: String?) {
            path.removeLast()
        }
        func parser(_ parser: XMLParser, foundCharacters string: String) { append(string) }
        func parser(_ parser: XMLParser, foundCDATA CDATABlock: Data) {
            if let text = String(data: CDATABlock, encoding: .utf8) { append(text) }
        }
        private func append(_ text: String) {
            guard path.count == 2, path.first == "profile", let key = path.last,
                  ["steamID64", "steamID", "avatarFull"].contains(key) else { return }
            values[key, default: ""] += text
        }
    }
}

struct SteamProfileSnapshot: Codable, Sendable {
    let steamID: UInt64
    let profile: SteamSettingsProfile
    let image: Data
    let updated: Date
    var isFresh: Bool { Date().timeIntervalSince(updated) < 6 * 3600 }
}

/// Parsing, cache I/O, and network retries run independently of SwiftUI's main actor.
actor SteamProfileLoader {
    typealias Fetch = @Sendable (URLRequest) async throws -> (Data, URLResponse)
    private let directory: URL
    private var memory: [UInt64: SteamProfileSnapshot] = [:]

    init(directory: URL) { self.directory = directory }

    func cached(_ steamID: UInt64) -> SteamProfileSnapshot? {
        if let hit = memory[steamID] { return hit }
        let file = directory.appendingPathComponent("\(steamID).json")
        guard let size = try? file.resourceValues(forKeys: [.fileSizeKey]).fileSize, size <= 3 * 1024 * 1024,
              let data = try? Data(contentsOf: file), let hit = try? JSONDecoder().decode(SteamProfileSnapshot.self, from: data),
              hit.steamID == steamID, !hit.image.isEmpty, hit.image.count <= 2 * 1024 * 1024 else { return nil }
        memory[steamID] = hit
        return hit
    }

    func refresh(steamID: UInt64, accessToken: String, refreshToken: String = "", fetch: Fetch,
                 prepareImage: @Sendable (Data) async -> Data?,
                 onTokenRenewed: (@Sendable (String, String?) -> Void)? = nil) async throws -> SteamProfileSnapshot {
        try Task.checkCancellation()
        var accessToken = accessToken
        if accessToken.isEmpty, !refreshToken.isEmpty {
            var request = URLRequest(url: URL(string: "https://api.steampowered.com/IAuthenticationService/GenerateAccessTokenForApp/v1/")!)
            request.httpMethod = "POST"
            request.setValue("application/x-www-form-urlencoded", forHTTPHeaderField: "Content-Type")
            let encoded = refreshToken.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? ""
            request.httpBody = Data("refresh_token=\(encoded)&steamid=\(steamID)&renewal_type=0".utf8)
            request.timeoutInterval = 10
            if let (data, response) = try? await fetch(request), (response as? HTTPURLResponse)?.statusCode == 200,
               data.count <= 64 * 1024, let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let body = root["response"] as? [String: Any], let token = body["access_token"] as? String,
               SteamSettingsProfile.steamID(refreshToken: token) == steamID {
                accessToken = token
                let rotated = (body["refresh_token"] as? String).flatMap {
                    !$0.isEmpty && SteamSettingsProfile.steamID(refreshToken: $0) == steamID ? $0 : nil
                }
                onTokenRenewed?(token, rotated)
            }
        }
        var requests: [URLRequest] = []
        if !accessToken.isEmpty {
            var url = URLComponents(string: "https://api.steampowered.com/ISteamUserOAuth/GetUserSummaries/v1/")!
            url.queryItems = [URLQueryItem(name: "access_token", value: accessToken),
                              URLQueryItem(name: "steamids", value: String(steamID))]
            requests.append(URLRequest(url: url.url!))
        }
        requests.append(URLRequest(url: URL(string: "https://steamcommunity.com/profiles/\(steamID)/?xml=1")!))
        for var request in requests {
            try Task.checkCancellation()
            request.timeoutInterval = 10
            do {
                let (data, response) = try await fetch(request)
                guard (response as? HTTPURLResponse)?.statusCode == 200 else { continue }
                let profile = request.url?.host == "api.steampowered.com"
                    ? SteamSettingsProfile.summary(data, steamID: steamID)
                    : SteamSettingsProfile.parse(data, steamID: steamID)
                guard let profile, let avatar = profile.avatarURL else { continue }
                var imageRequest = URLRequest(url: avatar)
                imageRequest.timeoutInterval = 10
                let (image, imageResponse) = try await fetch(imageRequest)
                guard (imageResponse as? HTTPURLResponse)?.statusCode == 200, image.count <= 2 * 1024 * 1024,
                      let prepared = await prepareImage(image), !prepared.isEmpty, prepared.count <= 2 * 1024 * 1024 else { continue }
                try Task.checkCancellation()
                let result = SteamProfileSnapshot(steamID: steamID, profile: profile, image: prepared, updated: Date())
                memory[steamID] = result
                // Cache only public profile fields and a bounded thumbnail, never credentials.
                if let encoded = try? JSONEncoder().encode(result) {
                    try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
                    try? encoded.write(to: directory.appendingPathComponent("\(steamID).json"), options: .atomic)
                }
                return result
            } catch {
                try Task.checkCancellation()
            }
        }
        throw URLError(.resourceUnavailable)
    }
}

/// Refuse redirects so a profile credential cannot leave the official API endpoint.
final class SteamProfileRedirects: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}
