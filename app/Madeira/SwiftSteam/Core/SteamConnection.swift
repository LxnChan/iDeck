// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright 2026 Jfishin, 125hz
// Madeira Converter Exception: see LICENSE-EXCEPTION.md
//
// Derived from Jfishin's Madeira Steam client, used in Madeira with the
// author's permission (see docs/STEAM_SIGNIN.md, "Provenance"). Adapted for
// the owned library and downloads (docs/STEAM_LIBRARY.md).

import Foundation

// MARK: - WebSocket Delegate

/// Logs WebSocket lifecycle events: protocol negotiation, server-initiated close.
/// URLSession calls these on its internal delegate queue.
private final class SteamWebSocketDelegate: NSObject, URLSessionWebSocketDelegate,
    URLSessionTaskDelegate, @unchecked Sendable {

    func urlSession(
        _ session: URLSession,
        webSocketTask: URLSessionWebSocketTask,
        didOpenWithProtocol protocol: String?
    ) {
        SteamLog.connection("cm websocket handshake protocol=\(`protocol` ?? "none")")
        // This is the ground truth — what protocol the server actually agreed to.
        // If nil, the server did not echo "steamdataport" in its 101 response.
        SteamLog.trace("WS handshake complete — server protocol: \(`protocol` ?? "(none, server did not echo)")")
    }

    func urlSession(
        _ session: URLSession,
        webSocketTask: URLSessionWebSocketTask,
        didCloseWith closeCode: URLSessionWebSocketTask.CloseCode,
        reason: Data?
    ) {
        SteamLog.connection("cm websocket closed code=\(closeCode.rawValue) reason-bytes=\(reason?.count ?? 0)")
        let reasonStr = reason.flatMap { String(data: $0, encoding: .utf8) } ?? ""
        SteamLog.trace("WS server closed — code: \(closeCode.rawValue) reason: \"\(reasonStr)\"")
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        if let error {
            SteamLog.connection("cm websocket completed reason=\(SteamCMTransportPolicy.sanitized(error))")
            SteamLog.trace("WS task completed with error: \(error.localizedDescription)")
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didFinishCollecting metrics: URLSessionTaskMetrics) {
        SteamNetworkMetrics.log(metrics, kind: "cm-websocket")
    }
}

// MARK: - SteamConnection

/// WebSocket transport to a Steam CM server (wss://).
/// TLS handles all encryption — no ChannelEncrypt handshake required.
/// Each binary WebSocket frame is exactly one complete Steam protocol message.
actor SteamConnection {
    private var webSocketTask: URLSessionWebSocketTask?
    private var urlSession: URLSession?
    private let wsDelegate = SteamWebSocketDelegate()
    private let serverList = CMServerList()
    private var currentEndpoint: String?
    private var activeConnect: UUID?
    private var preferCachedServers = false
    // Called on this transport actor. Sendable prevents a handler created on
    // the main actor from implicitly carrying that isolation across the boundary.
    private var messageHandler: (@Sendable (Data) -> Void)?
    private var disconnectHandler: (@Sendable (Error?) -> Void)?

    func setPreferCachedServers(_ enabled: Bool) {
        preferCachedServers = enabled
    }

    var isConnected: Bool {
        webSocketTask?.state == .running
    }

    // MARK: - Connect

    func connect() async throws {
        disconnect()
        let generation = UUID()
        activeConnect = generation
        var tried = Set<String>()
        var lastFailure: Error?
        for attempt in 1...3 {
            try Task.checkCancellation()
            guard activeConnect == generation else { throw CancellationError() }
            let server: CMServerList.CMServer
            do {
                if preferCachedServers {
                    server = try await serverList.getServer(excluding: tried, preferCache: true)
                } else {
                    server = try await serverList.getServer(excluding: tried)
                }
            }
            catch { throw lastFailure ?? error }
            guard activeConnect == generation else { throw CancellationError() }
            tried.insert(server.endpoint)
            let began = Date()
            SteamLog.connection("cm connect attempt=\(attempt) endpoint=\(server.endpoint) app-proxy=\(NetworkProxySettings.shared.isAppActive ? 1 : 0)")
            do {
                try await connect(to: server)
                guard activeConnect == generation else { throw CancellationError() }
                await serverList.markSuccess(endpoint: server.endpoint)
                guard activeConnect == generation else { throw CancellationError() }
                guard let task = webSocketTask else { throw CancellationError() }
                scheduleReceive(task)
                SteamLog.connection("cm connected endpoint=\(server.endpoint) elapsed-ms=\(Int(Date().timeIntervalSince(began) * 1000))")
                SteamLog.trace("WebSocket connected — ready for protocol messages")
                return
            } catch {
                guard activeConnect == generation else { throw CancellationError() }
                clearTransport()
                if Task.isCancelled || (error as NSError).code == NSURLErrorCancelled && (error as NSError).domain == NSURLErrorDomain {
                    throw CancellationError()
                }
                await serverList.markFailed(endpoint: server.endpoint)
                let failure = SteamCMTransportPolicy.sanitized(error)
                SteamLog.connection("cm failed endpoint=\(server.endpoint) elapsed-ms=\(Int(Date().timeIntervalSince(began) * 1000)) reason=\(failure)")
                SteamLog.event("[steam-cm-transport] attempt=\(attempt) reason=\(failure)")
                lastFailure = failure
                guard attempt < 3, SteamCMTransportPolicy.canTryAnotherServer(error) else { throw failure }
            }
        }
        throw lastFailure ?? SteamError.noServersAvailable
    }

    private func connect(to server: CMServerList.CMServer) async throws {
        currentEndpoint = server.endpoint
        SteamLog.trace("Connecting to CM: \(server.url)")

        // Build a custom URLSession with our delegate so we can observe the WS handshake.
        // The delegate tells us what protocol the server actually negotiated.
        let config = URLSessionConfiguration.default
        config.timeoutIntervalForRequest = 20
        NetworkProxySettings.shared.apply(to: config)
        let session = URLSession(configuration: config, delegate: wsDelegate, delegateQueue: nil)
        urlSession = session

        // IMPORTANT: Sec-WebSocket-Protocol is a CONTROLLED HEADER in URLSessionWebSocketTask.
        // Setting it via request.setValue is silently ignored by URLSession.
        // The only supported way is the `protocols` parameter below.
        // Without "steamdataport", Steam CM servers accept the WebSocket but do not
        // initialize a Steam session handler, so they silently ignore all messages.
        let task = session.webSocketTask(with: server.url, protocols: ["steamdataport"])
        webSocketTask = task
        task.resume()

        // Verify the connection completed (WebSocket handshake + ping round-trip)
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            task.sendPing { error in
                if let error {
                    cont.resume(throwing: error)
                } else {
                    cont.resume()
                }
            }
        }

    }

    // MARK: - Receive

    /// Continuously receive WebSocket binary frames.
    /// Each frame is one complete Steam protocol message — no TCP length/magic framing.
    nonisolated private func scheduleReceive(_ task: URLSessionWebSocketTask) {
        task.receive { [weak self] result in
            guard let self else { return }

            switch result {
            case .success(let message):
                switch message {
                case .data(let data):
                    Task { await self.dispatchMessage(data) }
                case .string(let text):
                    SteamLog.trace("unexpected text frame (\(text.utf8.count) bytes)")
                @unknown default:
                    break
                }
                // Schedule the next receive immediately to keep the loop running
                self.scheduleReceive(task)

            case .failure(let error):
                // NSPOSIXErrorDomain 57 "Socket is not connected" is a normal disconnect
                let nsError = error as NSError
                let isNormalClose = nsError.domain == NSPOSIXErrorDomain && nsError.code == 57
                if !isNormalClose {
                    SteamLog.trace("WS receive error: \(error.localizedDescription)")
                }
                Task { await self.handleDisconnect(task: task, error: isNormalClose ? nil : error) }
            }
        }
    }

    private func dispatchMessage(_ data: Data) {
        messageHandler?(data)
    }

    // MARK: - Send

    /// Send raw bytes as a binary WebSocket frame.
    /// Wire format: [4B masked EMsg][4B headerLen][protobuf header][body] — no TCP framing wrapper.
    func send(_ data: Data) async throws {
        guard let task = webSocketTask, task.state == .running else {
            throw SteamError.disconnected
        }
        try await task.send(.data(data))
    }

    func sendMessage(eMsg: EMsg, header: CMsgProtoBufHeader, body: Data) async throws {
        let encoded = SteamMessageCodec.encode(eMsg: eMsg, header: header, body: body)
        try await send(encoded)
    }

    /// WebSocket-level ping (transport keepalive).
    /// Steam protocol heartbeat is handled by SteamSession at the message level.
    func sendPing() async {
        webSocketTask?.sendPing { _ in }
    }

    // MARK: - Handlers

    func setMessageHandler(_ handler: @escaping @Sendable (Data) -> Void) {
        self.messageHandler = handler
    }

    func setDisconnectHandler(_ handler: @escaping @Sendable (Error?) -> Void) {
        self.disconnectHandler = handler
    }

    private func handleDisconnect(task: URLSessionWebSocketTask, error: Error?) {
        // Only fire disconnect once per connection — clear webSocketTask to prevent repeat
        guard webSocketTask === task else { return }
        let endpoint = currentEndpoint
        clearTransport()
        currentEndpoint = endpoint // reconnect() must still mark the disconnected CM as failed
        if let error {
            SteamLog.trace("Connection lost: \(error.localizedDescription)")
        } else {
            SteamLog.trace("Connection closed cleanly")
        }
        disconnectHandler?(error)
    }

    // MARK: - Disconnect

    private func clearTransport() {
        webSocketTask?.cancel(with: .goingAway, reason: nil)
        webSocketTask = nil
        urlSession?.invalidateAndCancel()
        urlSession = nil
        currentEndpoint = nil
    }

    func disconnect() {
        activeConnect = nil
        clearTransport()
        SteamLog.trace("Disconnected")
    }

    func reconnect() async throws {
        if let endpoint = currentEndpoint {
            await serverList.markFailed(endpoint: endpoint)
        }
        disconnect()
        try await connect()
    }
}

// MARK: - Unauthenticated CM Auth Transport

/// Shared fallback for IAuthenticationService when api.steampowered.com times out
/// or cannot be reached over HTTPS. Never sends ClientLogon, so it does not
/// conflict with an authenticated session or Madeira Dock.
actor SteamCMAuthTransport {
    static let shared = SteamCMAuthTransport()

    private static let preLogonSteamID: UInt64 = 76561197960265728
    private static let idleTimeout: UInt64 = 60_000_000_000

    private var connection: SteamConnection?
    private var connectTask: Task<SteamConnection, Error>?
    private var idleTask: Task<Void, Never>?
    private var jobIDCounter: UInt64 = 0
    private var pendingJobs: [UInt64: CheckedContinuation<SteamMessageCodec.IncomingMessage, Error>] = [:]

    func call(method: String, body: Data, timeout: TimeInterval = 15) async throws -> (Data, UInt32) {
        try Task.checkCancellation()
        let active = try await ensureConnected()
        try Task.checkCancellation()
        resetIdleTimer()

        jobIDCounter += 1
        let jobID = jobIDCounter

        var header = CMsgProtoBufHeader()
        header.steamid = 0
        header.clientSessionid = 0
        header.targetJobName = "Authentication.\(method)#1"
        header.jobidSource = jobID

        let encoded = SteamMessageCodec.encode(
            eMsg: .serviceMethodCallFromClientNonAuthed,
            header: header,
            body: body
        )

        var timeoutTask: Task<Void, Never>?
        defer { timeoutTask?.cancel() }
        let response: SteamMessageCodec.IncomingMessage = try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                pendingJobs[jobID] = continuation
                Task {
                    do {
                        try await active.send(encoded)
                    } catch {
                        await self.failPending(jobID: jobID, error: error)
                    }
                }
                timeoutTask = Task {
                    try? await Task.sleep(nanoseconds: UInt64(max(1, timeout) * 1_000_000_000))
                    guard !Task.isCancelled else { return }
                    await self.failPending(jobID: jobID, error: SteamError.connectionTimeout)
                }
            }
        } onCancel: {
            Task { await self.failPending(jobID: jobID, error: CancellationError()) }
        }

        let code = response.header.eresult > 0 ? UInt32(response.header.eresult) : 0
        return (response.body, code)
    }

    func disconnect() async {
        idleTask?.cancel()
        idleTask = nil
        connectTask?.cancel()
        connectTask = nil
        let existing = connection
        connection = nil
        failAllPending(SteamError.disconnected)
        await existing?.disconnect()
    }

    private func ensureConnected() async throws -> SteamConnection {
        if let existing = connection, await existing.isConnected {
            return existing
        }
        if let inFlight = connectTask {
            return try await inFlight.value
        }
        let task = Task<SteamConnection, Error> {
            let conn = SteamConnection()
            await conn.setPreferCachedServers(true)
            await conn.setMessageHandler { [weak self] data in
                Task { await self?.handleMessage(data, depth: 0) }
            }
            await conn.setDisconnectHandler { [weak self] error in
                Task { await self?.handleDisconnect(conn: conn, error: error) }
            }
            try await conn.connect()
            do {
                let hello = SteamMessageCodec.encodeClientMessage(
                    eMsg: .clientHello,
                    body: CMsgClientHello().serialize(),
                    steamID: Self.preLogonSteamID,
                    sessionID: 0
                )
                try await conn.send(hello)
            } catch {
                await conn.disconnect()
                throw error
            }
            return conn
        }
        connectTask = task
        defer { connectTask = nil }
        do {
            let conn = try await task.value
            connection = conn
            resetIdleTimer()
            return conn
        } catch {
            throw error
        }
    }

    private func resetIdleTimer() {
        idleTask?.cancel()
        idleTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: Self.idleTimeout)
            guard !Task.isCancelled else { return }
            await self?.disconnect()
        }
    }

    private func failPending(jobID: UInt64, error: Error) {
        if let cont = pendingJobs.removeValue(forKey: jobID) {
            cont.resume(throwing: error)
        }
    }

    private func failAllPending(_ error: Error) {
        let pending = pendingJobs
        pendingJobs.removeAll()
        for (_, cont) in pending {
            cont.resume(throwing: error)
        }
    }

    private func handleDisconnect(conn: SteamConnection, error: Error?) {
        guard connection === conn else { return }
        idleTask?.cancel()
        idleTask = nil
        connection = nil
        failAllPending(error.map { SteamCMTransportPolicy.sanitized($0) } ?? SteamError.disconnected)
    }

    private func handleMessage(_ data: Data, depth: Int) {
        guard depth < 4 else { return }
        guard let message = try? SteamMessageCodec.decode(data) else { return }
        if message.rawEMsg == EMsg.multi.rawValue {
            guard let multi = try? CMsgMulti.deserialize(from: message.body) else { return }
            var payload = multi.messageBody
            if multi.sizeUnzipped > 0 {
                guard let inflated = payload.gunzip(expectedSize: Int(multi.sizeUnzipped)) else { return }
                payload = inflated
            }
            var offset = 0
            while offset + 4 <= payload.count {
                let rawLength = payload.withUnsafeBytes {
                    $0.loadUnaligned(fromByteOffset: offset, as: UInt32.self)
                }
                let length = Int(UInt32(littleEndian: rawLength))
                offset += 4
                guard length >= 0, offset + length <= payload.count else { break }
                handleMessage(payload.subdata(in: offset..<offset + length), depth: depth + 1)
                offset += length
            }
            return
        }
        if message.header.jobidTarget != UInt64.max,
           let cont = pendingJobs.removeValue(forKey: message.header.jobidTarget) {
            cont.resume(returning: message)
        }
    }
}
