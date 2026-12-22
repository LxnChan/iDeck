// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright 2026 Jfishin, 125hz
// Madeira Converter Exception: see LICENSE-EXCEPTION.md
//
// The request construction comes from the per-flow helper in Jfishin's
// Madeira Steam client (used with the author's permission, see
// docs/STEAM_SIGNIN.md, "Provenance"); the shared transport and the
// x-eresult handling are 125hz's.

import Foundation

/// IAuthenticationService over HTTPS (api.steampowered.com), shared by the
/// QR and password flows.
///
/// Steam reports most authentication failures as HTTP 200 with an
/// `x-eresult` header and an empty body. The original port ignored that
/// header, so a wrong password or Steam Guard code turned into an empty
/// session followed by minutes of polling. The header is checked here and
/// mapped to a specific error. Request and response bodies are never logged.
enum SteamAuthAPI {
    private static let stateLock = NSLock()
    private static var _transportObserver: (@Sendable (String, URLSessionTaskMetrics) -> Void)?
    private static var _eventLogger: (@Sendable (String) -> Void)?
    private static var _proxyActive: (@Sendable () -> Bool)?
    private static var _fallbackCall: (@Sendable (String, Data) async throws -> (Data, UInt32))?
    private static var preferFallbackUntil: Date = .distantPast
    private static var preferFallbackProxyState: Bool = false

    static func configure(
        transportObserver: (@Sendable (String, URLSessionTaskMetrics) -> Void)? = nil,
        eventLogger: (@Sendable (String) -> Void)? = nil,
        proxyActive: (@Sendable () -> Bool)? = nil,
        fallbackCall: (@Sendable (String, Data) async throws -> (Data, UInt32))? = nil
    ) {
        stateLock.lock()
        _transportObserver = transportObserver
        _eventLogger = eventLogger
        _proxyActive = proxyActive
        _fallbackCall = fallbackCall
        preferFallbackUntil = .distantPast
        stateLock.unlock()
    }

    private final class MetricsDelegate: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
        let method: String
        let observer: (@Sendable (String, URLSessionTaskMetrics) -> Void)?
        init(method: String, observer: (@Sendable (String, URLSessionTaskMetrics) -> Void)?) {
            self.method = method
            self.observer = observer
        }
        func urlSession(_ session: URLSession, task: URLSessionTask, didFinishCollecting metrics: URLSessionTaskMetrics) {
            observer?(method, metrics)
        }
    }

    private static func canFallback(after error: Error) -> Bool {
        if let steam = error as? SteamError {
            switch steam {
            case .transportFailed(let domain, let code):
                return canFallback(after: NSError(domain: domain, code: code))
            default:
                return false
            }
        }
        var current: NSError? = error as NSError
        for _ in 0..<8 {
            guard let failure = current else { break }
            if failure.domain == NSPOSIXErrorDomain,
               [POSIXErrorCode.ENOMEM, .ENOBUFS, .EMFILE, .ENFILE].contains(where: { Int($0.rawValue) == failure.code }) {
                return false
            }
            current = failure.userInfo[NSUnderlyingErrorKey] as? NSError
        }
        let nsError = error as NSError
        guard nsError.domain == NSURLErrorDomain else { return false }
        switch URLError.Code(rawValue: nsError.code) {
        case .timedOut, .cannotFindHost, .cannotConnectToHost, .networkConnectionLost,
             .dnsLookupFailed, .secureConnectionFailed, .notConnectedToInternet:
            return true
        default:
            return false
        }
    }

    private static func errorSummary(_ error: Error) -> String {
        let nsError = error as NSError
        let domain = [NSURLErrorDomain, NSPOSIXErrorDomain, "kCFErrorDomainCFNetwork"].contains(nsError.domain)
            ? nsError.domain : String(describing: type(of: error))
        return "\(domain):\(nsError.code)"
    }

    private static func shouldPreferFallback(proxyNow: Bool) -> Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        guard _fallbackCall != nil else { return false }
        if proxyNow != preferFallbackProxyState {
            preferFallbackUntil = .distantPast
            return false
        }
        return Date() < preferFallbackUntil
    }

    private static func markFallbackPreferred(_ preferred: Bool, proxyNow: Bool) {
        stateLock.lock()
        preferFallbackProxyState = proxyNow
        preferFallbackUntil = preferred ? Date().addingTimeInterval(60) : .distantPast
        stateLock.unlock()
    }

    static func call(_ method: String, body: Data, httpMethod: String = "POST") async throws -> Data {
        stateLock.lock()
        let observer = _transportObserver
        let logger = _eventLogger
        let proxyNow = _proxyActive?() ?? false
        let fallback = _fallbackCall
        stateLock.unlock()

        if let fallback, shouldPreferFallback(proxyNow: proxyNow) {
            let cmResult: (Data, UInt32)?
            do {
                cmResult = try await callViaFallback(method: method, body: body, fallback: fallback, logger: logger)
            } catch is CancellationError {
                throw CancellationError()
            } catch {
                cmResult = nil
                markFallbackPreferred(false, proxyNow: proxyNow)
                logger?("auth fallback reset method=\(method) reason=\(errorSummary(error))")
            }
            if let (data, eresult) = cmResult {
                if eresult != 0 && eresult != 1 {
                    SteamLog.trace("\(method) cm eresult=\(eresult)")
                    throw error(for: eresult)
                }
                return data
            }
        }

        do {
            return try await callHTTPS(method, body: body, httpMethod: httpMethod, proxyNow: proxyNow, observer: observer, logger: logger)
        } catch is CancellationError {
            throw CancellationError()
        } catch let httpsError {
            guard let fallback, !Task.isCancelled, canFallback(after: httpsError) else {
                throw httpsError
            }
            logger?("auth https failed method=\(method) app-proxy=\(proxyNow ? 1 : 0) reason=\(errorSummary(httpsError)); trying cm")
            let cmResult: (Data, UInt32)
            do {
                cmResult = try await callViaFallback(method: method, body: body, fallback: fallback, logger: logger)
            } catch is CancellationError {
                throw CancellationError()
            } catch let cmError {
                logger?("auth cm failed method=\(method) reason=\(errorSummary(cmError))")
                throw httpsError
            }
            markFallbackPreferred(true, proxyNow: proxyNow)
            let (data, eresult) = cmResult
            if eresult != 0 && eresult != 1 {
                SteamLog.trace("\(method) cm eresult=\(eresult)")
                throw error(for: eresult)
            }
            return data
        }
    }

    private static func callViaFallback(
        method: String,
        body: Data,
        fallback: @Sendable (String, Data) async throws -> (Data, UInt32),
        logger: (@Sendable (String) -> Void)?
    ) async throws -> (Data, UInt32) {
        logger?("auth request method=\(method) transport=cm")
        let result = try await fallback(method, body)
        logger?("auth response method=\(method) transport=cm eresult=\(result.1) bytes=\(result.0.count)")
        return result
    }

    private static func callHTTPS(
        _ method: String,
        body: Data,
        httpMethod: String,
        proxyNow: Bool,
        observer: (@Sendable (String, URLSessionTaskMetrics) -> Void)?,
        logger: (@Sendable (String) -> Void)?
    ) async throws -> Data {
        let baseURL = "https://api.steampowered.com/IAuthenticationService/\(method)/v1/"

        // Percent-encode the base64 string. Base64 contains +, /, = — all need encoding
        // whether sent as a form body (POST) or a query parameter (GET).
        let base64 = body.base64EncodedString()
        let encoded = base64.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? base64

        var request: URLRequest
        if httpMethod == "GET" {
            request = URLRequest(url: URL(string: "\(baseURL)?input_protobuf_encoded=\(encoded)")!)
            request.httpMethod = "GET"
        } else {
            request = URLRequest(url: URL(string: baseURL)!)
            request.httpMethod = httpMethod
            request.setValue("application/x-www-form-urlencoded", forHTTPHeaderField: "Content-Type")
            request.httpBody = "input_protobuf_encoded=\(encoded)".data(using: .utf8)
        }
        request.timeoutInterval = 12
        request.cachePolicy = .reloadIgnoringLocalCacheData

        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 12
        config.timeoutIntervalForResource = 15
        config.waitsForConnectivity = false
        let delegate = observer.map { MetricsDelegate(method: method, observer: $0) }
        logger?("auth request method=\(method) transport=https app-proxy=\(proxyNow ? 1 : 0)")
        let session = NetworkProxySettings.shared.makeSession(configuration: config, delegate: delegate)
        defer { session.invalidateAndCancel() }
        let (data, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse else {
            throw SteamError.authenticationFailed("Steam did not respond. Check your internet connection.")
        }
        if http.statusCode == 429 { throw SteamError.rateLimited }
        guard http.statusCode == 200 else {
            throw SteamError.authenticationFailed("Steam sign-in is unavailable right now (HTTP \(http.statusCode)).")
        }
        if let text = http.value(forHTTPHeaderField: "x-eresult"), let code = UInt32(text), code != 1 {
            SteamLog.trace("\(method) eresult=\(code)")
            throw error(for: code)
        }
        return data
    }

    /// EResult values Steam returns from the authentication service.
    static func error(for code: UInt32) -> SteamError {
        switch code {
        case 5, 18: return .invalidCredentials               // InvalidPassword, AccountNotFound
        case 65, 88: return .authenticationFailed("That Steam Guard code is not correct. Try again with a new code.")
        case 84, 87: return .rateLimited                     // RateLimitExceeded, AccountLoginDeniedThrottle
        case 17: return .accountDisabled                     // Banned
        case 9, 27: return .authSessionExpired               // FileNotFound (expired session), Expired
        default: return .authenticationFailed("Steam refused the sign-in (code \(code)).")
        }
    }
}
