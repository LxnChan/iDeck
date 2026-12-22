// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright 2026 Jfishin, 125hz
// Madeira Converter Exception: see LICENSE-EXCEPTION.md
//
// Derived from Jfishin's Madeira Steam client, used in Madeira with the
// author's permission (see docs/STEAM_SIGNIN.md, "Provenance"). Substantially
// rewritten by 125hz for the owned library and downloads (docs/STEAM_LIBRARY.md).

import Foundation
import zlib
import CommonCrypto

/// Progress for one application install, across all of its depots.
struct SteamDownloadProgress: Equatable, Sendable {
    enum Phase: String, Sendable { case preparing, downloading, finishing }
    var phase: Phase = .preparing
    /// Compressed bytes to fetch for the whole install (all selected depots).
    var totalBytes: UInt64 = 0
    /// Compressed bytes already on disk, including chunks resumed from a
    /// previous attempt.
    var doneBytes: UInt64 = 0
    var bytesPerSecond: Double = 0
    var verification: SteamInstallRecovery.Progress?
    /// Compressed bytes satisfied locally (kept in place or copied from the old build).
    var reusedBytes: UInt64 = 0
    /// Compressed bytes that must be fetched from content servers for a delta update.
    var networkTotalBytes: UInt64 = 0
    /// Compressed bytes actually fetched from content servers so far.
    var networkDoneBytes: UInt64 = 0
    var reusedChunks: Int = 0
    var relocatedChunks: Int = 0
    var downloadChunks: Int = 0
    var unchangedDepots: Int = 0
    var removedFiles: Int = 0
    var isDeltaUpdate: Bool = false

    var fraction: Double {
        if isDeltaUpdate, networkTotalBytes > 0 {
            return min(1, Double(networkDoneBytes) / Double(networkTotalBytes))
        }
        return totalBytes > 0 ? min(1, Double(doneBytes) / Double(totalBytes)) : 0
    }
    var remainingTime: String? {
        guard verification == nil, bytesPerSecond.isFinite, bytesPerSecond > 0 else { return nil }
        let total = networkTotalBytes > 0 ? networkTotalBytes : totalBytes
        let done = networkTotalBytes > 0 ? networkDoneBytes : doneBytes
        guard total > done else { return nil }
        return Self.duration(Double(total - done) / bytesPerSecond)
    }
    static func duration(_ seconds: Double) -> String? {
        guard seconds.isFinite, seconds > 0, seconds < 1e12 else { return nil }
        if seconds < 60 { return "less than 1 min" }
        let minutes = Int(ceil(seconds / 60))
        let days = minutes / 1440, hours = minutes % 1440 / 60, mins = minutes % 60
        var parts: [String] = []
        if days > 0 { parts.append("\(days) \(days == 1 ? "day" : "days")") }
        if hours > 0 { parts.append("\(hours) \(hours == 1 ? "hour" : "hours")") }
        if mins > 0 { parts.append("\(mins) \(mins == 1 ? "min" : "mins")") }
        return parts.joined(separator: " ")
    }
}

/// Orchestrates downloading an owned application's Windows depots from the
/// Steam content network into a Steam library folder.
///
/// Follows Steam's content protocol: the account's depot key and the
/// manifest request code come from the CM connection, which issues them only
/// to an account that owns the depot; manifests and chunks come from content
/// servers over HTTPS. Nothing here alters the downloaded files.
///
/// Behaviour:
/// - All manifests are fetched first, so progress covers the whole install.
/// - Completed chunks are journaled per depot manifest; a cancelled, failed or
///   interrupted install resumes without re-fetching them.
/// - Files are sized to their manifest length, so an update that shrinks a
///   file cannot leave stale trailing bytes.
/// - Chunk writes happen on the download tasks with pwrite, never on the
///   main actor; a dedicated URLSession keeps chunks out of the URL cache.
/// - Manifest paths are validated to stay inside the install folder, and
///   directory names are folded case-insensitively (Windows semantics on a
///   case-sensitive iOS volume).
/// - Each chunk retries on other content servers before the install fails.
@MainActor
final class DepotDownloader {
    private let session: SteamCMSession
    private var depotKeys: [UInt32: Data] = [:]
    private var cdnAuthTokens: [String: String] = [:]  // "depot|host" -> "?auth=…" fragment
    private let maxConcurrentChunks = 8
    private let attemptsPerChunk = 5
    private let hostPoolSize = 6
    private var preparationID: UUID?

    private nonisolated static func makeHTTP() -> URLSession {
        let config = URLSessionConfiguration.ephemeral
        config.urlCache = nil
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        config.timeoutIntervalForRequest = 30
        config.timeoutIntervalForResource = 300
        config.httpMaximumConnectionsPerHost = 8
        NetworkProxySettings.shared.apply(to: config)
        return URLSession(configuration: config)
    }

    /// Replaces the content server directory (host tests only): the servers
    /// to fetch from, as `https://host` or `http://host:port` URLs.
    var contentHosts: ((_ appID: UInt32) async throws -> [String])?

    init(session: SteamCMSession) {
        self.session = session
    }

    // MARK: - Public API

    /// Computes a manifest-level delta preview for an installed game without
    /// modifying any files on disk. Fetches manifests only for changed depots.
    func planUpdate(_ app: SteamAppInfo, steamApps requestedSteamApps: URL,
                    manifestCacheURL: URL? = nil,
                    ownedDepots: @escaping () async -> Set<UInt32>? = { nil }) async throws -> SteamDeltaPlanSummary {
        let depots = app.installDepots()
        guard !depots.isEmpty else { throw SteamError.depotNotFound(app.appID) }
        let steamApps = requestedSteamApps.resolvingSymlinksInPath().standardizedFileURL
        let folderName = SteamInstallFiles.safeFolderName(app.installDir.isEmpty ? "app_\(app.appID)" : app.installDir)
        let installURL = steamApps.appendingPathComponent("common", isDirectory: true)
            .appendingPathComponent(folderName, isDirectory: true)
        let depotCacheDir = steamApps.appendingPathComponent("depotcache", isDirectory: true)
        let existingRecord = SteamInstallFiles.installRecord(appID: Int(app.appID), steamApps: steamApps)
        let canSkip = existingRecord.map { rec in
            rec.isFullyInstalled &&
            (rec.installDir.map { SteamInstallFiles.safeFolderName($0).caseInsensitiveCompare(folderName) == .orderedSame } ?? false)
        } ?? false

        var unchangedDepots: [SteamAppInfo.DepotInfo] = []
        var changedDepots: [SteamAppInfo.DepotInfo] = []
        for depot in depots {
            guard let gid = depot.publicManifestID else { continue }
            if canSkip, let rec = existingRecord, Self.depotMatchesRecord(depot, manifestGID: gid, record: rec) {
                unchangedDepots.append(depot)
            } else {
                changedDepots.append(depot)
            }
        }

        if changedDepots.isEmpty {
            let full = existingRecord.map { rec in
                unchangedDepots.reduce(UInt64(0)) { $0 &+ UInt64(max(0, rec.depotSize(for: $1.depotID) ?? 0)) }
            } ?? 0
            return SteamDeltaPlanSummary(unchangedDepots: unchangedDepots.count, changedDepots: 0,
                                         updatedFiles: 0, addedFiles: 0, removedFiles: 0, unchangedFiles: 0,
                                         totalChunks: 0, reusedInPlaceChunks: 0, relocatedChunks: 0, downloadChunks: 0,
                                         fullInstallBytes: full, downloadCompressedBytes: 0, downloadUncompressedBytes: 0,
                                         reusedBytes: full, stagingBytesRequired: 0, exactFromManifest: true)
        }

        let http = Self.makeHTTP()
        defer { http.invalidateAndCancel() }
        let hosts: [String]
        if let provider = contentHosts { hosts = try await provider(app.appID) }
        else { hosts = try await contentServers(appID: app.appID, http: http) }
        guard !hosts.isEmpty else { throw SteamError.chunkDownloadFailed("No content servers are available.") }
        let pool = Self.contentPool(hosts, maximum: hostPoolSize)
        let health = ContentHostHealth()

        var plans: [DepotPlan] = []
        var licenseSkipped: [UInt32] = []
        for depot in changedDepots {
            try Task.checkCancellation()
            guard let gid = depot.publicManifestID else { continue }
            let key: Data
            do {
                key = try await depotKey(depotID: depot.depotID, appID: app.appID)
            } catch SteamError.depotKeyNotFound(let refused) {
                if let owned = await ownedDepots(), !owned.isEmpty, !owned.contains(refused) {
                    licenseSkipped.append(refused)
                    continue
                }
                throw SteamError.depotKeyNotFound(refused)
            }
            let contentAppID = !app.freeToDownload ? (depot.fromApp ?? app.appID) : app.appID
            let manifest = try await fetchManifest(depotID: depot.depotID, appID: contentAppID,
                                                   manifestGID: gid, key: key, hosts: pool, http: http,
                                                   validateStorage: {})
            plans.append(DepotPlan(depotID: depot.depotID, manifestGID: gid, key: key, manifest: manifest,
                                   hosts: pool, auth: [:], declaredSize: depot.publicSizeBytes, health: health,
                                   oldManifestGID: existingRecord?.manifestGID(for: depot.depotID)))
        }
        guard !plans.isEmpty else {
            if let refused = licenseSkipped.first { throw SteamError.depotKeyNotFound(refused) }
            throw SteamError.depotNotFound(app.appID)
        }

        let unchangedRefs: [(depotID: UInt32, manifestGID: UInt64, sizeBytes: UInt64)] = unchangedDepots.compactMap { depot in
            guard let gid = depot.publicManifestID else { return nil }
            let size = UInt64(max(0, existingRecord?.depotSize(for: depot.depotID) ?? 0))
            return (depot.depotID, gid, size)
        }
        return try await Task.detached(priority: .utility) {
            try Self.previewDiff(plans: plans, unchanged: unchangedRefs,
                                 steamApps: steamApps, installURL: installURL,
                                 manifestCacheURL: manifestCacheURL, depotCacheDir: depotCacheDir)
        }.value
    }

    /// Download an app into `steamApps/common/<installdir>` and write its
    /// appmanifest. Returns the install folder. Throws CancellationError when
    /// the calling task is cancelled; completed chunks stay journaled.
    func install(_ app: SteamAppInfo, steamApps requestedSteamApps: URL,
                 validateStorage: @escaping @Sendable () async throws -> Void = {},
                 recoveryURL: URL? = nil, recoveryLibrary: String = "",
                 manifestCacheURL: URL? = nil,
                 skipUnchangedDepots: Bool = false,
                 forceVerifyAll: Bool = false,
                 ownedDepots: @escaping () async -> Set<UInt32>? = { nil },
                 progress report: @escaping (SteamDownloadProgress) -> Void) async throws -> URL {
        let depots = app.installDepots()
        guard !depots.isEmpty else { throw SteamError.depotNotFound(app.appID) }
        // One connection pool for the entire install, including retries. Capture
        // current proxy settings once; a resumed install gets a fresh session.
        let http = Self.makeHTTP()
        defer { http.invalidateAndCancel() }
        try await validateStorage()
        let steamApps = requestedSteamApps.resolvingSymlinksInPath().standardizedFileURL
        // Before the key requests, so a refused depot still has its selection logged.
        SteamLog.event("[steam-depot] selection app=\(app.appID) build=\(app.buildID) \(app.depotSelectionSummary())")

        let folderName = SteamInstallFiles.safeFolderName(app.installDir.isEmpty ? "app_\(app.appID)" : app.installDir)
        let installURL = steamApps.appendingPathComponent("common", isDirectory: true)
            .appendingPathComponent(folderName, isDirectory: true)
        let journalDir = steamApps.appendingPathComponent("downloading", isDirectory: true)
            .appendingPathComponent("\(app.appID)", isDirectory: true)
        try await validateStorage()
        _ = try SteamInstallFiles.confined(installURL, to: steamApps)
        _ = try SteamInstallFiles.confined(journalDir, to: steamApps)
        _ = try SteamInstallFiles.confined(steamApps.appendingPathComponent("depotcache"), to: steamApps)
        try FileManager.default.createDirectory(at: installURL, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: journalDir, withIntermediateDirectories: true)

        var state = SteamDownloadProgress()
        report(state)

        depotCache = steamApps.appendingPathComponent("depotcache", isDirectory: true)
        let existingRecord = forceVerifyAll ? nil : SteamInstallFiles.installRecord(appID: Int(app.appID), steamApps: steamApps)
        let canSkipUnchanged = skipUnchangedDepots && !forceVerifyAll && (existingRecord.map { rec in
            rec.isFullyInstalled &&
            (rec.installDir.map { SteamInstallFiles.safeFolderName($0).caseInsensitiveCompare(folderName) == .orderedSame } ?? false)
        } ?? false)

        var unchangedDepots: [SteamAppInfo.DepotInfo] = []
        var fetchDepots: [SteamAppInfo.DepotInfo] = []
        for depot in depots {
            guard let gid = depot.publicManifestID else { continue }
            if canSkipUnchanged, let rec = existingRecord, Self.depotMatchesRecord(depot, manifestGID: gid, record: rec) {
                unchangedDepots.append(depot)
            } else {
                fetchDepots.append(depot)
            }
        }
        state.unchangedDepots = unchangedDepots.count
        let isUpdate = existingRecord?.isFullyInstalled == true && !forceVerifyAll

        // Metadata-only build bump where every depot manifest GID already matches on disk.
        var accountID: UInt64 = 0
        if fetchDepots.isEmpty, let existingRecord {
            try Task.checkCancellation()
            try await validateStorage()
            var owners: [UInt32: UInt32] = [:]
            for depot in unchangedDepots { if let from = depot.fromApp, from != app.appID { owners[depot.depotID] = from } }
            let allInstalled: [AppManifestWriter.InstalledDepot] = unchangedDepots.compactMap { depot in
                guard let gid = depot.publicManifestID else { return nil }
                return AppManifestWriter.InstalledDepot(depotID: Int(depot.depotID), manifestGID: gid,
                                                        size: existingRecord.depotSize(for: depot.depotID))
            }
            let own = allInstalled.filter { owners[UInt32($0.depotID)] == nil }
            let shared = allInstalled.filter { owners[UInt32($0.depotID)] != nil }
            let totalSize = allInstalled.reduce(UInt64(0)) { $0 &+ UInt64(max(0, $1.size ?? 0)) }
            let finalSize = totalSize > 0 ? totalSize : UInt64(max(0, existingRecord.sizeOnDisk ?? 0))
            _ = try SteamInstallFiles.confined(steamApps.appendingPathComponent("appmanifest_\(app.appID).acf"), to: steamApps)
            try AppManifestWriter.writeManifest(
                appID: app.appID, name: app.name, installDir: folderName, buildID: app.buildID,
                steamID: accountID, sizeOnDisk: finalSize,
                steamAppsPath: steamApps.path, installedDepots: own,
                sharedDepots: shared.map { ($0.depotID, Int(owners[UInt32($0.depotID)]!)) },
                customExecutables: existingRecord.customExecutables)
            try? FileManager.default.removeItem(at: journalDir)
            state.phase = .finishing
            state.totalBytes = max(1, finalSize)
            state.doneBytes = state.totalBytes
            state.isDeltaUpdate = true
            report(state)
            SteamLog.event("[steam-depot] update noop app=\(app.appID) build=\(app.buildID) unchanged-depots=\(unchangedDepots.count)")
            return installURL
        }

        let hosts: [String]
        if let provider = contentHosts { hosts = try await provider(app.appID) } else { hosts = try await contentServers(appID: app.appID, http: http) }
        guard !hosts.isEmpty else { throw SteamError.chunkDownloadFailed("No content servers are available.") }

        // 1. Keys, manifests and per-host authorization for every depot to fetch.
        let health = ContentHostHealth()
        let pool = Self.contentPool(hosts, maximum: hostPoolSize)
        var plans: [DepotPlan] = []
        var licenseSkipped: [UInt32] = []
        // The logged-on account, for the install record. Read while the session
        // is connected: it idles out during a long download.
        for depot in fetchDepots {
            try Task.checkCancellation()
            guard let gid = depot.publicManifestID else { continue }
            let key: Data
            do {
                key = try await depotKey(depotID: depot.depotID, appID: app.appID)
            } catch SteamError.depotKeyNotFound(let refused) {
                // A depot Steam refuses AND the account's licenses do not
                // include is content this account does not own (another
                // edition, extra content): it is left out. Any other refusal
                // still fails.
                if let owned = await ownedDepots(), !owned.isEmpty, !owned.contains(refused) {
                    licenseSkipped.append(refused)
                    continue
                }
                throw SteamError.depotKeyNotFound(refused)
            }
            if session.steamID != 0 { accountID = session.steamID }
            let contentAppID = !app.freeToDownload ? (depot.fromApp ?? app.appID) : app.appID
            let manifest = try await fetchManifest(depotID: depot.depotID, appID: contentAppID,
                                                   manifestGID: gid, key: key, hosts: pool, http: http, validateStorage: validateStorage)
            var auth: [String: String] = [:]
            for host in pool {
                auth[host] = await cdnAuthFragment(depotID: depot.depotID, appID: contentAppID, host: host)
            }
            plans.append(DepotPlan(depotID: depot.depotID, manifestGID: gid, key: key, manifest: manifest,
                                   hosts: pool, auth: auth,
                                   declaredSize: depot.publicSizeBytes, health: health,
                                   oldManifestGID: existingRecord?.manifestGID(for: depot.depotID)))
        }
        if !licenseSkipped.isEmpty {
            SteamLog.event("[steam-depot] license app=\(app.appID) skipped=\(licenseSkipped.map(String.init).joined(separator: ",")) kept=\(plans.map { String($0.depotID) }.joined(separator: ","))")
        }
        guard !plans.isEmpty || !unchangedDepots.isEmpty else {
            if let refused = licenseSkipped.first { throw SteamError.depotKeyNotFound(refused) }
            throw SteamError.depotNotFound(app.appID)
        }

        // 2. Prepare files, apply local chunk reuse/relocation, and load journals off the main actor.
        let useDelta = isUpdate || manifestCacheURL != nil || !unchangedDepots.isEmpty
        let unchangedRefs: [(depotID: UInt32, manifestGID: UInt64, sizeBytes: UInt64)] = unchangedDepots.compactMap { depot in
            guard let gid = depot.publicManifestID else { return nil }
            let size = UInt64(max(0, existingRecord?.depotSize(for: depot.depotID) ?? 0))
            return (depot.depotID, gid, size)
        }
        let depotCacheDir = steamApps.appendingPathComponent("depotcache", isDirectory: true)
        try await validateStorage()
        let preparationID = UUID()
        self.preparationID = preparationID
        defer { if self.preparationID == preparationID { self.preparationID = nil } }
        let preparation = Task.detached(priority: .userInitiated) { () -> DeltaPrepared in
            if let recoveryURL {
                var files: [SteamInstallRecovery.File] = [], folded: [String: String] = [:]
                for plan in plans {
                    for file in plan.manifest.files where !file.isDirectory && file.flags & 0x200 == 0 {
                        try Task.checkCancellation()
                        guard let relative = SteamInstallFiles.safeRelativePath(file.filename, folded: &folded) else { continue }
                        files.append(.init(relative: relative, size: file.size, chunks: file.chunks.map {
                            .init(offset: $0.offset, length: $0.uncompressedSize, sha: $0.sha)
                        }))
                    }
                }
                try SteamInstallRecovery.save(.init(library: recoveryLibrary, folder: folderName, files: files), at: recoveryURL)
            }
            if useDelta {
                return try Self.prepareDelta(plans: plans, unchanged: unchangedRefs,
                                             steamApps: steamApps, installURL: installURL, journalDir: journalDir,
                                             manifestCacheURL: manifestCacheURL, depotCacheDir: depotCacheDir,
                                             isUpdate: isUpdate,
                                             progress: { [weak self] value in
                                                 Task { @MainActor in
                                                     guard self?.preparationID == preparationID else { return }
                                                     var update = SteamDownloadProgress()
                                                     update.verification = value
                                                     report(update)
                                                 }
                                             })
            }
            let base = try Self.prepare(plans: plans, steamApps: steamApps, installURL: installURL, journalDir: journalDir,
                progress: { [weak self] value in
                    Task { @MainActor in
                        guard self?.preparationID == preparationID else { return }
                        var update = SteamDownloadProgress()
                        update.verification = value
                        report(update)
                    }
                })
            return DeltaPrepared(base: base, writePaths: base.paths, stagedMoves: [], obsoleteFiles: [],
                                 reusedCompressed: base.doneBytes, networkTotalCompressed: base.totalBytes - min(base.doneBytes, base.totalBytes),
                                 reusedChunks: 0, relocatedChunks: 0, downloadChunks: base.pending.reduce(0) { $0 + $1.count },
                                 isDelta: false)
        }
        let preparedDelta = try await withTaskCancellationHandler { try await preparation.value } onCancel: { preparation.cancel() }
        let prepared = preparedDelta.base
        self.preparationID = nil
        try Task.checkCancellation()
        state.totalBytes = prepared.totalBytes
        state.doneBytes = prepared.doneBytes
        state.reusedBytes = preparedDelta.reusedCompressed
        state.networkTotalBytes = preparedDelta.networkTotalCompressed
        state.networkDoneBytes = 0
        state.reusedChunks = preparedDelta.reusedChunks
        state.relocatedChunks = preparedDelta.relocatedChunks
        state.downloadChunks = preparedDelta.downloadChunks
        state.removedFiles = preparedDelta.obsoleteFiles.count
        state.isDeltaUpdate = preparedDelta.isDelta
        state.phase = .downloading
        report(state)
        SteamLog.event("[steam-depot] install begin app=\(app.appID) depots=\(plans.count) unchanged=\(unchangedDepots.count) files=\(prepared.fileCount) resume=\(prepared.doneBytes > 0 ? 1 : 0) delta=\(preparedDelta.isDelta ? 1 : 0) reused=\(preparedDelta.reusedChunks) relocated=\(preparedDelta.relocatedChunks) download=\(preparedDelta.downloadChunks) remove=\(preparedDelta.obsoleteFiles.count)")

        let remaining = prepared.remainingUncompressed
        try await validateStorage()
        let capacity = StorageCapacity.read(at: installURL)
        SteamLog.event("[steam-depot] space app=\(app.appID) needed=\(remaining) \(capacity.diagnostic)")
        try Self.checkSpace(remaining, capacity: capacity)

        // 3. Chunks.
        let started = Date()
        var lastReport = Date.distantPast
        var lastStorageCheck = Date.distantPast
        for (index, plan) in plans.enumerated() {
            try await validateStorage()
            _ = try SteamInstallFiles.confined(prepared.journals[index], to: steamApps)
            let journal = try JournalWriter(url: prepared.journals[index])
            defer { try? journal.close() }
            let work = prepared.pending[index]
            let paths = preparedDelta.writePaths[index]
            let existing = prepared.existing[index]
            let skipVerify = preparedDelta.isDelta
            let maximum = maxConcurrentChunks, attempts = attemptsPerChunk
            try await withThrowingTaskGroup(of: (UInt64, UInt64, Bool).self) { group in
                var next = 0
                func enqueue() {
                    guard next < work.count else { return }
                    let item = work[next]; next += 1
                    let chunk = plan.manifest.files[item.file].chunks[item.chunk]
                    let path = paths[item.file]
                    let verify = !skipVerify && existing[item.file]
                    group.addTask {
                        try Task.checkCancellation()
                        try await validateStorage()
                        if verify, Self.chunkAlreadyPresent(chunk, path: path) {
                            return (item.key, UInt64(chunk.compressedSize), false)
                        }
                        try await Self.fetchChunk(chunk, plan: plan, path: path, root: steamApps, attempts: attempts,
                                                  seed: item.file &+ item.chunk, http: http, validateStorage: validateStorage)
                        return (item.key, UInt64(chunk.compressedSize), true)
                    }
                }
                for _ in 0..<min(maximum, work.count) { enqueue() }
                for try await (key, bytes, fetched) in group {
                    try Task.checkCancellation()
                    if Date().timeIntervalSince(lastStorageCheck) >= 1 {
                        try await validateStorage()
                        lastStorageCheck = Date()
                    }
                    try journal.append(key)
                    state.doneBytes += bytes
                    if fetched {
                        state.networkDoneBytes += bytes
                    } else {
                        state.reusedBytes += bytes
                        state.reusedChunks += 1
                        if state.networkTotalBytes >= bytes { state.networkTotalBytes -= bytes }
                    }
                    let now = Date()
                    if now.timeIntervalSince(lastReport) >= 0.25 {
                        lastReport = now
                        let elapsed = now.timeIntervalSince(started)
                        if elapsed > 1 {
                            state.bytesPerSecond = Double(state.networkDoneBytes) / elapsed
                        }
                        report(state)
                    }
                    enqueue()
                }
            }
            try journal.close()
        }

        // 4. Commit staged files atomically, then update install records.
        try Task.checkCancellation()
        try await validateStorage()
        state.phase = .finishing
        state.doneBytes = state.totalBytes
        state.networkDoneBytes = state.networkTotalBytes
        report(state)
        for move in preparedDelta.stagedMoves {
            try Task.checkCancellation()
            try await validateStorage()
            _ = try SteamInstallFiles.confined(move.source, to: steamApps)
            _ = try SteamInstallFiles.confined(move.destination, to: steamApps)
            try FileManager.default.createDirectory(at: move.destination.deletingLastPathComponent(), withIntermediateDirectories: true)
            if rename(move.source.path, move.destination.path) != 0 {
                throw SteamError.chunkDownloadFailed("Cannot replace an updated game file (errno \(errno)).")
            }
        }
        let updatedInstalled = plans.map { plan in
            AppManifestWriter.InstalledDepot(depotID: Int(plan.depotID), manifestGID: plan.manifestGID,
                                             size: Int64(plan.manifest.totalUncompressedSize))
        }
        let keptInstalled: [AppManifestWriter.InstalledDepot] = unchangedDepots.compactMap { depot in
            guard let gid = depot.publicManifestID else { return nil }
            return AppManifestWriter.InstalledDepot(depotID: Int(depot.depotID), manifestGID: gid,
                                                    size: existingRecord?.depotSize(for: depot.depotID))
        }
        let allInstalled = (updatedInstalled + keptInstalled).sorted { $0.depotID < $1.depotID }
        let totalUncompressed = allInstalled.reduce(UInt64(0)) { $0 &+ UInt64(max(0, $1.size ?? 0)) }
        // Depots taken from another app are that app's content. Valve's client
        // refuses a launch until the owner app has its own record, so both
        // records are written the way the client writes them.
        var owners: [UInt32: UInt32] = [:]
        for depot in depots { if let from = depot.fromApp, from != app.appID { owners[depot.depotID] = from } }
        let own = allInstalled.filter { owners[UInt32($0.depotID)] == nil }
        let shared = allInstalled.filter { owners[UInt32($0.depotID)] != nil }
        let updatedShared = updatedInstalled.filter { owners[UInt32($0.depotID)] != nil }
        // Files Valve's client must customize per user before they run, as
        // Windows-style install-relative paths for the record's CheckGuid block.
        var customSet = Set<String>()
        var custom: [String] = []
        func addCustom(_ path: String) {
            if customSet.insert(path.lowercased()).inserted { custom.append(path) }
        }
        for plan in plans {
            for file in plan.manifest.files where file.flags & DepotManifest.customExecutableFlag != 0 && !file.isDirectory {
                addCustom(file.filename.replacingOccurrences(of: "/", with: "\\"))
            }
        }
        if !unchangedDepots.isEmpty {
            if let cacheDir = manifestCacheURL {
                for depot in unchangedDepots {
                    guard let gid = depot.publicManifestID else { continue }
                    if let snap = SteamManifestSnapshot.load(from: cacheDir, depotID: depot.depotID, manifestGID: gid) {
                        for file in snap.files where file.flags & DepotManifest.customExecutableFlag != 0 && !file.isDirectory {
                            addCustom(file.filename.replacingOccurrences(of: "/", with: "\\"))
                        }
                    } else if let rec = existingRecord {
                        for path in rec.customExecutables { addCustom(path) }
                    }
                }
            } else if let rec = existingRecord {
                for path in rec.customExecutables { addCustom(path) }
            }
        }
        if !custom.isEmpty { SteamLog.event("[steam-record] custom-executables app=\(app.appID) custom=\(custom.count)") }
        _ = try SteamInstallFiles.confined(steamApps.appendingPathComponent("appmanifest_\(app.appID).acf"), to: steamApps)
        try AppManifestWriter.writeManifest(
            appID: app.appID, name: app.name, installDir: folderName, buildID: app.buildID,
            steamID: accountID, sizeOnDisk: totalUncompressed > 0 ? totalUncompressed : prepared.totalUncompressed,
            steamAppsPath: steamApps.path, installedDepots: own,
            sharedDepots: shared.map { ($0.depotID, Int(owners[UInt32($0.depotID)]!)) },
            customExecutables: custom)
        if !updatedShared.isEmpty {
            var written = 0, skipped = 0
            for ownerID in Set(owners.values).sorted() {
                let ownerDepots = updatedShared.filter { owners[UInt32($0.depotID)] == ownerID }
                guard !ownerDepots.isEmpty else { continue }
                // The owner keeps its own installdir, as in the record Valve's
                // client writes for it ("Shared Only"); the files stay in this
                // app's folder. Skipping owners with another folder left GTA V
                // Enhanced's owner 1899670 (installdir RGLSC) without the depot,
                // and every launch failed with "required app 1899670 not ready".
                guard let owner = app.sharedOwners[ownerID] else {
                    skipped += 1; continue
                }
                let ownerFolder = SteamInstallFiles.safeFolderName(owner.installDir)
                _ = try SteamInstallFiles.confined(steamApps.appendingPathComponent("appmanifest_\(ownerID).acf"), to: steamApps)
                try AppManifestWriter.mergeOwnerManifest(ownerAppID: ownerID, ownerName: owner.name, ownerBuildID: owner.buildID,
                                                         installDir: ownerFolder.isEmpty ? folderName : ownerFolder,
                                                         steamID: accountID, steamAppsPath: steamApps.path,
                                                         depots: ownerDepots)
                written += 1
            }
            SteamLog.event("[steam-shared-record] app=\(app.appID) shared=\(shared.count) owners-written=\(written) owners-skipped=\(skipped)")
        }

        // 5. Remove files dropped by the new manifest (never touching user files).
        if !preparedDelta.obsoleteFiles.isEmpty {
            var removed = 0
            for url in preparedDelta.obsoleteFiles {
                guard let safe = try? SteamInstallFiles.confined(url, to: installURL) else { continue }
                if (try? FileManager.default.removeItem(at: safe)) != nil {
                    removed += 1
                    Self.pruneEmptyParents(startingAt: safe.deletingLastPathComponent(), stoppingAt: installURL)
                }
            }
            SteamLog.event("[steam-depot] obsolete app=\(app.appID) removed=\(removed)")
        }

        // 6. Persist compact manifest snapshots for future delta updates & prune old GIDs.
        if let cacheDir = manifestCacheURL {
            var kept = Set<String>()
            for depot in unchangedDepots {
                if let gid = depot.publicManifestID {
                    kept.insert(SteamManifestSnapshot.fileName(depotID: depot.depotID, manifestGID: gid))
                }
            }
            for plan in plans {
                let name = SteamManifestSnapshot.fileName(depotID: plan.depotID, manifestGID: plan.manifestGID)
                kept.insert(name)
                try? plan.manifest.snapshot().save(to: cacheDir)
            }
            SteamManifestSnapshot.prune(cacheDir: cacheDir, keeping: kept)
        }
        try? FileManager.default.removeItem(at: journalDir)
        SteamLog.event("[steam-depot] install complete app=\(app.appID) bytes=\(totalUncompressed > 0 ? totalUncompressed : prepared.totalUncompressed) seconds=\(Int(Date().timeIntervalSince(started)))")
        return installURL
    }

    private struct StagedMove: Sendable {
        let source: URL
        let destination: URL
    }

    private struct ChunkSource: Sendable {
        let path: String
        let offset: UInt64
        let length: UInt32
    }

    private struct DeltaPrepared: Sendable {
        var base: Prepared
        var writePaths: [[String]]
        var stagedMoves: [StagedMove]
        var obsoleteFiles: [URL]
        var reusedCompressed: UInt64
        var networkTotalCompressed: UInt64
        var reusedChunks: Int
        var relocatedChunks: Int
        var downloadChunks: Int
        var isDelta: Bool
    }

    private nonisolated static func depotMatchesRecord(_ depot: SteamAppInfo.DepotInfo,
                                                       manifestGID: UInt64,
                                                       record: SteamInstallRecord) -> Bool {
        if let from = depot.fromApp {
            return record.sharedDepots[depot.depotID] == Int(from) && record.ownerManifests[depot.depotID] == manifestGID
        }
        return record.installedDepots[depot.depotID] == manifestGID
    }

    private nonisolated static func loadPreviousManifest(depotID: UInt32, oldGID: UInt64, key: Data?,
                                                         manifestCacheURL: URL?, depotCacheDir: URL?) -> SteamManifestSnapshot? {
        if let manifestCacheURL, let snap = SteamManifestSnapshot.load(from: manifestCacheURL, depotID: depotID, manifestGID: oldGID) {
            return snap
        }
        if let depotCacheDir, let key {
            let file = depotCacheDir.appendingPathComponent("\(depotID)_\(oldGID).manifest")
            let parent = depotCacheDir.deletingLastPathComponent()
            if (try? SteamInstallFiles.confined(file, to: parent)) != nil,
               let attrs = try? FileManager.default.attributesOfItem(atPath: file.path),
               attrs[.type] as? FileAttributeType != .typeSymbolicLink,
               let size = (attrs[.size] as? NSNumber)?.intValue, size > 0, size <= SteamManifestSnapshot.maxSnapshotBytes,
               let data = try? Data(contentsOf: file),
               let parsed = try? DepotManifest.parse(depotID: depotID, manifestGID: oldGID, data: data, depotKey: key) {
                return parsed.snapshot()
            }
        }
        return nil
    }

    private nonisolated static func previewDiff(plans: [DepotPlan],
                                                unchanged: [(depotID: UInt32, manifestGID: UInt64, sizeBytes: UInt64)],
                                                steamApps: URL,
                                                installURL: URL,
                                                manifestCacheURL: URL?,
                                                depotCacheDir: URL?) throws -> SteamDeltaPlanSummary {
        var oldSnapshots: [UInt32: SteamManifestSnapshot] = [:]
        var oldFolded: [String: String] = [:]
        var oldChunks: [Data: ChunkSource] = [:]
        var oldFilesByLower: [String: (size: UInt64, chunks: [SteamManifestSnapshot.Chunk])] = [:]
        var allOldKnown = true
        let maxIndexedChunks = 500_000

        for plan in plans {
            try Task.checkCancellation()
            guard let oldGID = plan.oldManifestGID,
                  let snap = loadPreviousManifest(depotID: plan.depotID, oldGID: oldGID, key: plan.key,
                                                  manifestCacheURL: manifestCacheURL, depotCacheDir: depotCacheDir) else {
                allOldKnown = false
                continue
            }
            oldSnapshots[plan.depotID] = snap
            for file in snap.files where !file.isDirectory && file.flags & 0x200 == 0 {
                guard let rel = SteamInstallFiles.safeRelativePath(file.filename, folded: &oldFolded) else { continue }
                let lower = rel.lowercased()
                oldFilesByLower[lower] = (file.size, file.chunks)
                let srcURL = installURL.appendingPathComponent(rel)
                if (try? SteamInstallFiles.confined(srcURL, to: steamApps)) != nil {
                    for chunk in file.chunks where chunk.sha.count == 20 && oldChunks.count < maxIndexedChunks {
                        if oldChunks[chunk.sha] == nil {
                            oldChunks[chunk.sha] = ChunkSource(path: srcURL.path, offset: chunk.offset, length: chunk.uncompressedSize)
                        }
                    }
                }
            }
        }

        var unchangedPaths = Set<String>()
        var allUnchangedKnown = true
        var unchangedBytes: UInt64 = 0
        for item in unchanged {
            unchangedBytes &+= item.sizeBytes
            if let snap = loadPreviousManifest(depotID: item.depotID, oldGID: item.manifestGID, key: nil,
                                               manifestCacheURL: manifestCacheURL, depotCacheDir: depotCacheDir) {
                var folded: [String: String] = [:]
                for file in snap.files where !file.isDirectory && file.flags & 0x200 == 0 {
                    if let rel = SteamInstallFiles.safeRelativePath(file.filename, folded: &folded) {
                        unchangedPaths.insert(rel.lowercased())
                    }
                }
            } else {
                allUnchangedKnown = false
            }
        }

        var newFolded: [String: String] = [:]
        var activePaths = unchangedPaths
        var updatedFiles = 0, addedFiles = 0, unchangedFiles = 0
        var totalChunks = 0, reusedInPlace = 0, relocated = 0, downloadChunks = 0
        var downloadCompressed: UInt64 = 0, downloadUncompressed: UInt64 = 0, reusedBytes: UInt64 = unchangedBytes
        var stagingRequired: UInt64 = 0
        var changedUncompressed: UInt64 = 0

        for plan in plans {
            try Task.checkCancellation()
            let hasOld = oldSnapshots[plan.depotID] != nil
            for file in plan.manifest.files where !file.isDirectory && file.flags & 0x200 == 0 {
                guard let rel = SteamInstallFiles.safeRelativePath(file.filename, folded: &newFolded) else { continue }
                let lower = rel.lowercased()
                activePaths.insert(lower)
                changedUncompressed &+= file.size
                let oldEntry = oldFilesByLower[lower]
                var inPlaceByOffset: [UInt64: (sha: Data, len: UInt32)] = [:]
                if let oldEntry {
                    for c in oldEntry.chunks { inPlaceByOffset[c.offset] = (c.sha, c.uncompressedSize) }
                }
                var fileReused = 0, fileRelocated = 0, fileDownload = 0
                for chunk in file.chunks {
                    totalChunks += 1
                    if hasOld, let prev = inPlaceByOffset[chunk.offset], prev.sha == chunk.sha, prev.len == chunk.uncompressedSize {
                        reusedInPlace += 1
                        fileReused += 1
                        reusedBytes &+= UInt64(chunk.uncompressedSize)
                    } else if let src = oldChunks[chunk.sha], src.length == chunk.uncompressedSize {
                        relocated += 1
                        fileRelocated += 1
                        reusedBytes &+= UInt64(chunk.uncompressedSize)
                    } else {
                        downloadChunks += 1
                        fileDownload += 1
                        downloadCompressed &+= UInt64(chunk.compressedSize)
                        downloadUncompressed &+= UInt64(chunk.uncompressedSize)
                    }
                }
                if fileRelocated > 0 { stagingRequired &+= file.size }
                if oldEntry == nil {
                    addedFiles += 1
                } else if fileDownload == 0 && fileRelocated == 0 && oldEntry!.size == file.size {
                    unchangedFiles += 1
                } else {
                    updatedFiles += 1
                }
            }
        }

        let removedFiles: Int
        if allOldKnown && (unchanged.isEmpty || allUnchangedKnown) {
            removedFiles = oldFilesByLower.keys.filter { !activePaths.contains($0) }.count
        } else {
            removedFiles = 0
        }

        return SteamDeltaPlanSummary(
            unchangedDepots: unchanged.count,
            changedDepots: plans.count,
            updatedFiles: updatedFiles,
            addedFiles: addedFiles,
            removedFiles: removedFiles,
            unchangedFiles: unchangedFiles,
            totalChunks: totalChunks,
            reusedInPlaceChunks: reusedInPlace,
            relocatedChunks: relocated,
            downloadChunks: downloadChunks,
            fullInstallBytes: unchangedBytes &+ changedUncompressed,
            downloadCompressedBytes: downloadCompressed,
            downloadUncompressedBytes: downloadUncompressed,
            reusedBytes: reusedBytes,
            stagingBytesRequired: stagingRequired,
            exactFromManifest: allOldKnown
        )
    }

    private nonisolated static func prepareDelta(plans: [DepotPlan],
                                                 unchanged: [(depotID: UInt32, manifestGID: UInt64, sizeBytes: UInt64)],
                                                 steamApps: URL,
                                                 installURL: URL,
                                                 journalDir: URL,
                                                 manifestCacheURL: URL?,
                                                 depotCacheDir: URL?,
                                                 isUpdate: Bool,
                                                 progress: ((SteamInstallRecovery.Progress) -> Void)? = nil) throws -> DeltaPrepared {
        let fm = FileManager.default
        let stageDir = journalDir.appendingPathComponent("stage", isDirectory: true)
        _ = try SteamInstallFiles.confined(stageDir, to: steamApps)
        var status = SteamInstallRecovery.Progress(), verificationPaths: [String: String] = [:]
        for plan in plans {
            for file in plan.manifest.files {
                try Task.checkCancellation()
                guard file.flags & 0x200 == 0,
                      SteamInstallFiles.safeRelativePath(file.filename, folded: &verificationPaths) != nil,
                      !file.isDirectory else { continue }
                status.totalChunks += file.chunks.count
                for chunk in file.chunks { status.totalBytes += UInt64(chunk.uncompressedSize) }
            }
        }
        progress?(status)
        var lastReport = ProcessInfo.processInfo.systemUptime

        // 1. Load old manifests for relocation indexing and obsolete-file detection.
        var oldChunks: [Data: ChunkSource] = [:]
        var oldRelativePaths: [String] = []
        var oldFolded: [String: String] = [:]
        var allOldKnown = true
        let maxIndexedChunks = 500_000
        for plan in plans {
            try Task.checkCancellation()
            guard let oldGID = plan.oldManifestGID,
                  let snap = loadPreviousManifest(depotID: plan.depotID, oldGID: oldGID, key: plan.key,
                                                  manifestCacheURL: manifestCacheURL, depotCacheDir: depotCacheDir) else {
                allOldKnown = false
                continue
            }
            for file in snap.files where !file.isDirectory && file.flags & 0x200 == 0 {
                guard let rel = SteamInstallFiles.safeRelativePath(file.filename, folded: &oldFolded) else { continue }
                oldRelativePaths.append(rel)
                let srcURL = installURL.appendingPathComponent(rel)
                guard (try? SteamInstallFiles.confined(srcURL, to: steamApps)) != nil else { continue }
                var st = stat()
                guard stat(srcURL.path, &st) == 0, st.st_size > 0 else { continue }
                let diskSize = UInt64(st.st_size)
                for chunk in file.chunks where chunk.sha.count == 20 && oldChunks.count < maxIndexedChunks {
                    guard chunk.offset <= diskSize, UInt64(chunk.uncompressedSize) <= diskSize - chunk.offset else { continue }
                    if oldChunks[chunk.sha] == nil {
                        oldChunks[chunk.sha] = ChunkSource(path: srcURL.path, offset: chunk.offset, length: chunk.uncompressedSize)
                    }
                }
            }
        }
        var unchangedPaths = Set<String>()
        var allUnchangedKnown = true
        for item in unchanged {
            if let snap = loadPreviousManifest(depotID: item.depotID, oldGID: item.manifestGID, key: nil,
                                               manifestCacheURL: manifestCacheURL, depotCacheDir: depotCacheDir) {
                var folded: [String: String] = [:]
                for file in snap.files where !file.isDirectory && file.flags & 0x200 == 0 {
                    if let rel = SteamInstallFiles.safeRelativePath(file.filename, folded: &folded) {
                        unchangedPaths.insert(rel.lowercased())
                    }
                }
            } else {
                allUnchangedKnown = false
            }
        }

        // Preserve journals belonging to the current target manifests and clean old ones.
        let journalNames = Set(plans.map { "depot_\($0.depotID)_\($0.manifestGID).journal" })
        for name in (try? fm.contentsOfDirectory(atPath: journalDir.path)) ?? [] {
            if name == "stage" || journalNames.contains(name) { continue }
            try? fm.removeItem(at: journalDir.appendingPathComponent(name))
        }

        // 2. Classify every chunk without modifying any existing file on disk.
        enum ChunkAction {
            case keepInPlace
            case alreadyStaged
            case relocate(ChunkSource)
            case download
        }
        struct FilePlan {
            let depotIndex: Int
            let fileIndex: Int
            let targetURL: URL
            let stageURL: URL
            let size: UInt64
            let hadContent: Bool
            var actions: [ChunkAction]
            var usesStaging: Bool
        }

        var folded: [String: String] = [:]
        var activePaths = unchangedPaths
        var depotPaths: [[String]] = []
        var depotWritePaths: [[String]] = []
        var depotExisting: [[Bool]] = []
        var depotJournals: [URL] = []
        var filePlans: [FilePlan] = []
        var result = Prepared()
        var validStageNames = Set<String>()

        for (depotIndex, plan) in plans.enumerated() {
            try Task.checkCancellation()
            let journalURL = journalDir.appendingPathComponent("depot_\(plan.depotID)_\(plan.manifestGID).journal")
            _ = try SteamInstallFiles.confined(journalURL, to: steamApps)
            let done = JournalWriter.load(journalURL)
            depotJournals.append(journalURL)
            var paths = Array(repeating: "", count: plan.manifest.files.count)
            var writePaths = Array(repeating: "", count: plan.manifest.files.count)
            var existing = Array(repeating: false, count: plan.manifest.files.count)
            for (fileIndex, file) in plan.manifest.files.enumerated() {
                try Task.checkCancellation()
                guard file.flags & 0x200 == 0,
                      let relative = SteamInstallFiles.safeRelativePath(file.filename, folded: &folded) else {
                    if file.flags & 0x200 == 0 { SteamLog.trace("rejected manifest path in depot \(plan.depotID)") }
                    continue
                }
                let url = installURL.appendingPathComponent(relative)
                _ = try SteamInstallFiles.confined(url, to: steamApps)
                if file.isDirectory {
                    try fm.createDirectory(at: url, withIntermediateDirectories: true)
                    continue
                }
                try fm.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
                activePaths.insert(relative.lowercased())
                var before = stat()
                let hadContent = stat(url.path, &before) == 0 && before.st_size > 0
                paths[fileIndex] = url.path
                writePaths[fileIndex] = url.path
                existing[fileIndex] = hadContent
                result.fileCount += 1
                result.totalUncompressed &+= file.size
                let stageName = "\(plan.depotID)_\(fileIndex).part"
                let stageURL = stageDir.appendingPathComponent(stageName)
                var hasStageFile = false
                var stageStat = stat()
                if stat(stageURL.path, &stageStat) == 0, stageStat.st_size > 0 { hasStageFile = true }

                var actions: [ChunkAction] = []
                actions.reserveCapacity(file.chunks.count)
                var wantsStaging = false
                for (chunkIndex, chunk) in file.chunks.enumerated() {
                    try Task.checkCancellation()
                    let key = WorkItem(file: fileIndex, chunk: chunkIndex).key
                    result.totalBytes &+= UInt64(chunk.compressedSize)
                    let action: ChunkAction
                    if hasStageFile, done.contains(key), chunkAlreadyPresent(chunk, path: stageURL.path) {
                        action = .alreadyStaged
                    } else if hadContent, chunkAlreadyPresent(chunk, path: url.path) {
                        action = .keepInPlace
                    } else if let src = oldChunks[chunk.sha], src.length == chunk.uncompressedSize,
                              !(src.path == url.path && src.offset == chunk.offset) {
                        action = .relocate(src)
                        wantsStaging = true
                    } else {
                        action = .download
                    }
                    actions.append(action)
                    status.checkedBytes &+= UInt64(chunk.uncompressedSize)
                    status.checkedChunks += 1
                    let now = ProcessInfo.processInfo.systemUptime
                    if now - lastReport >= 0.2, status.checkedChunks < status.totalChunks {
                        progress?(status)
                        lastReport = now
                    }
                }
                if wantsStaging { validStageNames.insert(stageName) }
                filePlans.append(FilePlan(depotIndex: depotIndex, fileIndex: fileIndex,
                                          targetURL: url, stageURL: stageURL,
                                          size: file.size, hadContent: hadContent,
                                          actions: actions, usesStaging: wantsStaging))
            }
            depotPaths.append(paths)
            depotWritePaths.append(writePaths)
            depotExisting.append(existing)
        }

        // Remove stale staging files from previous manifests.
        for name in (try? fm.contentsOfDirectory(atPath: stageDir.path)) ?? [] where !validStageNames.contains(name) {
            try? fm.removeItem(at: stageDir.appendingPathComponent(name))
        }

        // 3. Ensure safe staging fits on disk; otherwise convert relocations to downloads.
        let estimatedDownloadUncompressed: UInt64 = filePlans.reduce(0) { sum, fp in
            let file = plans[fp.depotIndex].manifest.files[fp.fileIndex]
            return sum &+ fp.actions.enumerated().reduce(0) { acc, pair in
                if case .download = pair.element { return acc &+ UInt64(file.chunks[pair.offset].uncompressedSize) }
                return acc
            }
        }
        let stagedBytesRequired: UInt64 = filePlans.filter(\.usesStaging).reduce(0) { $0 &+ $1.size }
        if stagedBytesRequired > 0 {
            let cap = StorageCapacity.read(at: installURL)
            let needed = stagedBytesRequired.addingReportingOverflow(estimatedDownloadUncompressed)
            let canStage = !needed.overflow && (cap.available.map { $0 >= 0 && UInt64($0) >= needed.partialValue } ?? false)
            if !canStage {
                for i in filePlans.indices where filePlans[i].usesStaging {
                    filePlans[i].usesStaging = false
                    for j in filePlans[i].actions.indices {
                        if case .relocate = filePlans[i].actions[j] { filePlans[i].actions[j] = .download }
                        if case .alreadyStaged = filePlans[i].actions[j] { filePlans[i].actions[j] = .download }
                    }
                }
            }
        }

        // 4. Perform all local copies into staging files BEFORE resizing/modifying any target file.
        var stagedMoves: [StagedMove] = []
        var anyStageCreated = false
        for i in filePlans.indices where filePlans[i].usesStaging {
            try Task.checkCancellation()
            if !anyStageCreated {
                try fm.createDirectory(at: stageDir, withIntermediateDirectories: true)
                anyStageCreated = true
            }
            let fp = filePlans[i]
            let file = plans[fp.depotIndex].manifest.files[fp.fileIndex]
            _ = try SteamInstallFiles.confined(fp.stageURL, to: steamApps)
            _ = try sizeFile(fp.stageURL.path, to: fp.size)
            depotWritePaths[fp.depotIndex][fp.fileIndex] = fp.stageURL.path
            stagedMoves.append(StagedMove(source: fp.stageURL, destination: fp.targetURL))
            let journal = try JournalWriter(url: depotJournals[fp.depotIndex])
            defer { try? journal.close() }
            for chunkIndex in fp.actions.indices {
                try Task.checkCancellation()
                let chunk = file.chunks[chunkIndex]
                let key = WorkItem(file: fp.fileIndex, chunk: chunkIndex).key
                switch fp.actions[chunkIndex] {
                case .alreadyStaged:
                    break
                case .keepInPlace:
                    if copyVerifiedChunk(chunk, from: fp.targetURL.path, sourceOffset: chunk.offset,
                                         to: fp.stageURL.path, destOffset: chunk.offset, root: steamApps) {
                        try? journal.append(key)
                    } else {
                        filePlans[i].actions[chunkIndex] = .download
                    }
                case .relocate(let src):
                    if copyVerifiedChunk(chunk, from: src.path, sourceOffset: src.offset,
                                         to: fp.stageURL.path, destOffset: chunk.offset, root: steamApps) {
                        try? journal.append(key)
                    } else {
                        filePlans[i].actions[chunkIndex] = .download
                    }
                case .download:
                    break
                }
            }
            try journal.close()
        }

        // 5. Resize non-staged target files and build pending download queues & exact byte counts.
        var depotPending = Array(repeating: [WorkItem](), count: plans.count)
        var reusedCompressed: UInt64 = 0
        var networkTotalCompressed: UInt64 = 0
        var reusedChunks = 0, relocatedChunks = 0, downloadChunks = 0
        for fp in filePlans {
            try Task.checkCancellation()
            let file = plans[fp.depotIndex].manifest.files[fp.fileIndex]
            let writePath = depotWritePaths[fp.depotIndex][fp.fileIndex]
            let allocated: UInt64
            if fp.usesStaging {
                var st = stat()
                if stat(writePath, &st) == 0 {
                    let blocks = UInt64(max(0, st.st_blocks)).multipliedReportingOverflow(by: 512)
                    allocated = blocks.overflow ? UInt64.max : blocks.partialValue
                } else {
                    allocated = 0
                }
            } else {
                allocated = try sizeFile(fp.targetURL.path, to: fp.size)
            }
            var pendingBytes: UInt64 = 0
            for (chunkIndex, action) in fp.actions.enumerated() {
                let chunk = file.chunks[chunkIndex]
                switch action {
                case .keepInPlace, .alreadyStaged:
                    reusedCompressed &+= UInt64(chunk.compressedSize)
                    reusedChunks += 1
                case .relocate:
                    reusedCompressed &+= UInt64(chunk.compressedSize)
                    relocatedChunks += 1
                case .download:
                    depotPending[fp.depotIndex].append(WorkItem(file: fp.fileIndex, chunk: chunkIndex))
                    pendingBytes &+= UInt64(chunk.uncompressedSize)
                    networkTotalCompressed &+= UInt64(chunk.compressedSize)
                    downloadChunks += 1
                }
            }
            result.remainingUncompressed &+= min(pendingBytes, fp.size - min(fp.size, allocated))
        }

        result.paths = depotPaths
        result.existing = depotExisting
        result.pending = depotPending
        result.journals = depotJournals
        result.doneBytes = reusedCompressed

        var obsoleteFiles: [URL] = []
        if isUpdate && allOldKnown && (unchanged.isEmpty || allUnchangedKnown) {
            var seenObsolete = Set<String>()
            for rel in oldRelativePaths {
                let lower = rel.lowercased()
                guard !activePaths.contains(lower), seenObsolete.insert(lower).inserted else { continue }
                let candidate = installURL.appendingPathComponent(rel)
                guard (try? SteamInstallFiles.confined(candidate, to: installURL)) != nil else { continue }
                var st = stat()
                if stat(candidate.path, &st) == 0, (st.st_mode & S_IFMT) == S_IFREG {
                    obsoleteFiles.append(candidate)
                }
            }
        }

        progress?(status)
        return DeltaPrepared(base: result, writePaths: depotWritePaths, stagedMoves: stagedMoves,
                             obsoleteFiles: obsoleteFiles, reusedCompressed: reusedCompressed,
                             networkTotalCompressed: networkTotalCompressed, reusedChunks: reusedChunks,
                             relocatedChunks: relocatedChunks, downloadChunks: downloadChunks,
                             isDelta: isUpdate || relocatedChunks > 0 || !unchanged.isEmpty)
    }

    private nonisolated static func copyVerifiedChunk(_ chunk: DepotManifest.ChunkEntry,
                                                      from sourcePath: String, sourceOffset: UInt64,
                                                      to destPath: String, destOffset: UInt64,
                                                      root: URL) -> Bool {
        let length = Int(chunk.uncompressedSize)
        guard chunk.sha.count == Int(CC_SHA1_DIGEST_LENGTH), length > 0,
              length <= ContentDecryptor.maximumChunkBytes else { return false }
        guard (try? SteamInstallFiles.confined(URL(fileURLWithPath: sourcePath), to: root)) != nil,
              (try? SteamInstallFiles.confined(URL(fileURLWithPath: destPath), to: root)) != nil else { return false }
        let srcFD = open(sourcePath, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
        guard srcFD >= 0 else { return false }
        defer { close(srcFD) }
        var buffer = [UInt8](repeating: 0, count: length)
        var totalRead = 0
        while totalRead < length {
            let n = buffer.withUnsafeMutableBytes {
                pread(srcFD, $0.baseAddress! + totalRead, length - totalRead, off_t(sourceOffset) + off_t(totalRead))
            }
            if n <= 0 { return false }
            totalRead += n
        }
        var digest = [UInt8](repeating: 0, count: Int(CC_SHA1_DIGEST_LENGTH))
        _ = CC_SHA1(buffer, CC_LONG(length), &digest)
        guard Data(digest) == chunk.sha else { return false }
        let dstFD = open(destPath, O_WRONLY | O_NOFOLLOW | O_CLOEXEC)
        guard dstFD >= 0 else { return false }
        defer { close(dstFD) }
        var written = 0
        while written < length {
            let n = buffer.withUnsafeBytes {
                pwrite(dstFD, $0.baseAddress! + written, length - written, off_t(destOffset) + off_t(written))
            }
            if n <= 0 { return false }
            written += n
        }
        return true
    }

    private nonisolated static func pruneEmptyParents(startingAt dir: URL, stoppingAt root: URL) {
        let fm = FileManager.default
        let stop = root.standardizedFileURL.path
        var current = dir.standardizedFileURL
        while current.path.hasPrefix(stop + "/") {
            guard (try? SteamInstallFiles.confined(current, to: root)) != nil,
                  let items = try? fm.contentsOfDirectory(atPath: current.path), items.isEmpty else { break }
            try? fm.removeItem(at: current)
            current = current.deletingLastPathComponent()
        }
    }

    /// Whether a previous attempt left resumable progress for this app.
    static func hasPartialDownload(appID: UInt32, steamApps: URL) -> Bool {
        let dir = steamApps.appendingPathComponent("downloading/\(appID)", isDirectory: true)
        return ((try? FileManager.default.contentsOfDirectory(atPath: dir.path)) ?? []).contains { $0.hasSuffix(".journal") }
    }

    // MARK: - Plan

    struct DepotPlan: Sendable {
        let depotID: UInt32
        let manifestGID: UInt64
        let key: Data
        let manifest: DepotManifest
        let hosts: [String]
        let auth: [String: String]
        let declaredSize: UInt64
        let health: ContentHostHealth
        var oldManifestGID: UInt64? = nil
    }

    struct WorkItem: Sendable {
        let file: Int
        let chunk: Int
        var key: UInt64 { UInt64(file) << 32 | UInt64(chunk) }
    }

    struct Prepared: Sendable {
        var paths: [[String]] = []       // per depot, per file: absolute path ("" = skipped)
        var existing: [[Bool]] = []      // per depot, per file: had content before this install
        var pending: [[WorkItem]] = []   // per depot: chunks still to fetch
        var journals: [URL] = []
        var totalBytes: UInt64 = 0
        var doneBytes: UInt64 = 0
        var totalUncompressed: UInt64 = 0
        var remainingUncompressed: UInt64 = 0
        var fileCount = 0
    }

    private nonisolated static func checkSpace(_ needed: UInt64, capacity: StorageCapacity.Reading) throws {
        guard needed > 0 else { return }
        guard let free = capacity.available else {
            throw SteamError.chunkDownloadFailed("Could not read free space at the install location. Check that the drive is connected and try again.")
        }
        let available = UInt64(free)
        if available < needed { throw SteamError.insufficientDiskSpace(needed: needed, available: available) }
    }

    private nonisolated static func prepare(plans: [DepotPlan], steamApps: URL, installURL: URL, journalDir: URL,
                                            progress: ((SteamInstallRecovery.Progress) -> Void)? = nil) throws -> Prepared {
        let fm = FileManager.default
        var result = Prepared()
        var folded: [String: String] = [:]   // lowercased relative dir -> first spelling
        var status = SteamInstallRecovery.Progress(), verificationPaths: [String: String] = [:]
        for plan in plans {
            for file in plan.manifest.files {
                try Task.checkCancellation()
                guard file.flags & 0x200 == 0,
                      SteamInstallFiles.safeRelativePath(file.filename, folded: &verificationPaths) != nil,
                      !file.isDirectory else { continue }
                status.totalChunks += file.chunks.count
                for chunk in file.chunks { status.totalBytes += UInt64(chunk.uncompressedSize) }
            }
        }
        progress?(status)
        var lastReport = ProcessInfo.processInfo.systemUptime
        let journalNames = Set(plans.map { "depot_\($0.depotID)_\($0.manifestGID).journal" })
        // A journal for an older manifest describes different file contents.
        for name in (try? fm.contentsOfDirectory(atPath: journalDir.path)) ?? [] where !journalNames.contains(name) {
            try? fm.removeItem(at: journalDir.appendingPathComponent(name))
        }
        for plan in plans {
            try Task.checkCancellation()
            let journalURL = journalDir.appendingPathComponent("depot_\(plan.depotID)_\(plan.manifestGID).journal")
            _ = try SteamInstallFiles.confined(journalURL, to: steamApps)
            let done = JournalWriter.load(journalURL)
            var paths: [String] = []
            var existing: [Bool] = []
            var pending: [WorkItem] = []
            paths.reserveCapacity(plan.manifest.files.count)
            for (fileIndex, file) in plan.manifest.files.enumerated() {
                try Task.checkCancellation()
                // Symlinks (flag 0x200) have no Windows meaning here; skip them.
                guard file.flags & 0x200 == 0,
                      let relative = SteamInstallFiles.safeRelativePath(file.filename, folded: &folded) else {
                    if file.flags & 0x200 == 0 { SteamLog.trace("rejected manifest path in depot \(plan.depotID)") }
                    paths.append(""); existing.append(false); continue
                }
                let url = installURL.appendingPathComponent(relative)
                _ = try SteamInstallFiles.confined(url, to: steamApps)
                if file.isDirectory {
                    try fm.createDirectory(at: url, withIntermediateDirectories: true)
                    paths.append(""); existing.append(false); continue
                }
                try fm.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
                var before = stat()
                let hadContent = stat(url.path, &before) == 0 && before.st_size > 0
                existing.append(hadContent)
                let allocated = try sizeFile(url.path, to: file.size)
                paths.append(url.path)
                result.fileCount += 1
                result.totalUncompressed += file.size
                var pendingBytes: UInt64 = 0
                for (chunkIndex, chunk) in file.chunks.enumerated() {
                    let item = WorkItem(file: fileIndex, chunk: chunkIndex)
                    result.totalBytes += UInt64(chunk.compressedSize)
                    try Task.checkCancellation()
                    if done.contains(item.key), chunkAlreadyPresent(chunk, path: url.path) {
                        result.doneBytes += UInt64(chunk.compressedSize)
                    } else {
                        pending.append(item)
                        pendingBytes += UInt64(chunk.uncompressedSize)
                    }
                    status.checkedBytes += UInt64(chunk.uncompressedSize)
                    status.checkedChunks += 1
                    let now = ProcessInfo.processInfo.systemUptime
                    if now - lastReport >= 0.2, status.checkedChunks < status.totalChunks {
                        progress?(status)
                        lastReport = now
                    }
                }
                // A failed attempt may leave a full-length sparse file. Its
                // logical size does not mean its blocks have been allocated.
                // Query after resizing, since non-sparse volumes allocate here.
                result.remainingUncompressed += min(pendingBytes, file.size - min(file.size, allocated))
            }
            result.paths.append(paths)
            result.existing.append(existing)
            result.pending.append(pending)
            result.journals.append(journalURL)
        }
        progress?(status)
        return result
    }

    /// Create or resize a file to its manifest length. Existing bytes below
    /// that length are kept so resumed and updated installs reuse them.
    private nonisolated static func sizeFile(_ path: String, to size: UInt64) throws -> UInt64 {
        let fd = open(path, O_WRONLY | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0o644)
        guard fd >= 0 else { throw SteamError.chunkDownloadFailed("Cannot create a game file (errno \(errno)).") }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0 else { throw SteamError.chunkDownloadFailed("Cannot inspect a game file (errno \(errno)).") }
        if UInt64(info.st_size) != size, ftruncate(fd, off_t(size)) != 0 {
            throw SteamError.chunkDownloadFailed("Cannot size a game file (errno \(errno)).")
        }
        guard fstat(fd, &info) == 0 else { throw SteamError.chunkDownloadFailed("Cannot inspect game file allocation (errno \(errno)).") }
        let blocks = UInt64(max(0, info.st_blocks)).multipliedReportingOverflow(by: 512)
        return blocks.overflow ? UInt64.max : blocks.partialValue
    }

    // MARK: - Chunks

    /// A chunk's ID is the SHA-1 of its uncompressed bytes. When a file
    /// already had content (an update, or a resume without a journal), bytes
    /// that already match are kept instead of downloaded again.
    private nonisolated static func chunkAlreadyPresent(_ chunk: DepotManifest.ChunkEntry, path: String) -> Bool {
        let length = Int(chunk.uncompressedSize)
        guard chunk.sha.count == Int(CC_SHA1_DIGEST_LENGTH), length > 0,
              length <= ContentDecryptor.maximumChunkBytes else { return false }
        let fd = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        var buffer = [UInt8](repeating: 0, count: length)
        let read = buffer.withUnsafeMutableBytes { pread(fd, $0.baseAddress, length, off_t(chunk.offset)) }
        guard read == length else { return false }
        var digest = [UInt8](repeating: 0, count: Int(CC_SHA1_DIGEST_LENGTH))
        _ = CC_SHA1(buffer, CC_LONG(length), &digest)
        return Data(digest) == chunk.sha
    }

    private nonisolated static func fetchChunk(_ chunk: DepotManifest.ChunkEntry, plan: DepotPlan,
                                               path: String, root: URL, attempts: Int, seed: Int, http: URLSession,
                                               validateStorage: @Sendable () async throws -> Void) async throws {
        var lastError: Error = SteamError.chunkDownloadFailed("No content server responded.")
        let budget = max(1, max(attempts, plan.hosts.count))
        var tried = Set<String>()
        for attempt in 0..<budget {
            try Task.checkCancellation()
            try await validateStorage()
            // Healthy servers first, starting from a per-chunk offset.
            let order = plan.health.order(plan.hosts, seed: seed)
            guard !order.isEmpty else { throw lastError }
            if tried.count == Set(order).count { tried.removeAll() }
            let host = order.first { !tried.contains($0) }!
            tried.insert(host)
            let url = "\(host)/depot/\(plan.depotID)/chunk/\(chunk.shaHex)\(plan.auth[host] ?? "")"
            let data: Data
            do {
                let encrypted = try await download(url, http: http)
                try Task.checkCancellation()
                data = try ContentDecryptor.processChunk(encryptedData: encrypted, depotKey: plan.key,
                                                             expectedCRC: chunk.crc,
                                                             expectedSize: Int(chunk.uncompressedSize))
                guard data.count == Int(chunk.uncompressedSize) else { throw SteamError.checksumMismatch }
            } catch is CancellationError {
                throw CancellationError()
            } catch {
                if Task.isCancelled { throw CancellationError() }
                // Changing servers cannot recover exhausted local resources.
                if SteamNetworkFailure.isResourceExhaustion(error) { throw error }
                lastError = error
                plan.health.recordFailure(host, reason: failureReason(error))
                SteamLog.trace("chunk attempt \(attempt + 1) failed: \(failureReason(error))")
                // Storage failures stop the install; only content/network
                // failures are eligible for another CDN attempt.
                try await validateStorage()
                if attempt + 1 < budget { try await Task.sleep(nanoseconds: UInt64(attempt + 1) * 400_000_000) }
                continue
            }
            try Task.checkCancellation()
            try await validateStorage()
            try write(data, to: path, root: root, offset: chunk.offset)
            plan.health.recordSuccess(host)
            return
        }
        throw lastError
    }

    /// Keep error identity even when URLSession returns an NSError that does not
    /// bridge to URLError. Never include URLs, authorization tokens, or userInfo.
    nonisolated static func failureReason(_ error: Error) -> String {
        let failure = error as NSError
        if failure.domain == NSURLErrorDomain { return "url\(failure.code)" }
        if failure.domain == NSPOSIXErrorDomain { return "posix-\(failure.code)" }
        if let http = error as? HTTPFailure { return "http-\(http.status)" }
        if case SteamError.chunkDecodeFailed(let format) = error { return "decode-\(format)" }
        if case SteamError.checksumMismatch = error { return "checksum" }
        if case SteamError.decompressionFailed = error { return "decompress" }
        if case SteamError.decryptionFailed = error { return "decrypt" }
        return "other"
    }

    struct HTTPFailure: LocalizedError {
        let status: Int
        var errorDescription: String? { "Content server returned HTTP \(status). Try again; completed downloads are kept." }
    }

    private nonisolated static func write(_ data: Data, to path: String, root: URL, offset: UInt64) throws {
        try Task.checkCancellation()
        _ = try SteamInstallFiles.confined(URL(fileURLWithPath: path), to: root)
        let fd = open(path, O_WRONLY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { throw SteamError.chunkDownloadFailed("Cannot open a game file (errno \(errno)).") }
        defer { close(fd) }
        try data.withUnsafeBytes { raw in
            var written = 0
            while written < raw.count {
                try Task.checkCancellation()
                let n = pwrite(fd, raw.baseAddress! + written, raw.count - written, off_t(offset) + off_t(written))
                guard n > 0 else { throw SteamError.chunkDownloadFailed("Cannot write a game file (errno \(errno)).") }
                written += n
            }
        }
    }

    private nonisolated static func download(_ urlString: String, http: URLSession) async throws -> Data {
        guard let url = URL(string: urlString) else { throw SteamError.chunkDownloadFailed("Invalid content URL.") }
        let (data, response) = try await http.data(from: url)
        guard let status = (response as? HTTPURLResponse)?.statusCode, (200...299).contains(status) else {
            throw HTTPFailure(status: (response as? HTTPURLResponse)?.statusCode ?? 0)
        }
        return data
    }

    // MARK: - Manifest

    private func fetchManifest(depotID: UInt32, appID: UInt32, manifestGID: UInt64,
                               key: Data, hosts: [String], http: URLSession, validateStorage: @Sendable () async throws -> Void) async throws -> DepotManifest {
        let requestCode = try await manifestRequestCode(depotID: depotID, appID: appID, manifestGID: manifestGID)
        var lastError: Error = SteamError.manifestFetchFailed("No content server returned the manifest.")
        for host in hosts.prefix(6) {
            try Task.checkCancellation()
            let auth = await cdnAuthFragment(depotID: depotID, appID: appID, host: host)
            let code = requestCode == 0 ? "" : "/\(requestCode)"
            let parsed: (DepotManifest, Data)
            do {
                let raw = try await Self.download("\(host)/depot/\(depotID)/manifest/\(manifestGID)/5\(code)\(auth)", http: http)
                try Task.checkCancellation()
                let parsing = Task.detached(priority: .userInitiated) {
                    try Task.checkCancellation()
                    return try Self.parseManifestKeepingPayload(raw, depotID: depotID, manifestGID: manifestGID, key: key)
                }
                parsed = try await withTaskCancellationHandler { try await parsing.value } onCancel: { parsing.cancel() }
            } catch is CancellationError {
                throw CancellationError()
            } catch {
                if SteamNetworkFailure.isResourceExhaustion(error) { throw error }
                lastError = error
                SteamLog.event("[steam-cdn] manifest failed host=\(URL(string: host)?.host ?? "invalid") reason=\(Self.failureReason(error))")
                try Task.checkCancellation()
                try await validateStorage()
                continue
            }
            try Task.checkCancellation()
            try await validateStorage()
            let (manifest, payload) = parsed
            // Cache writes are storage operations, so failures are not CDN retries.
            if let cache = depotCache, manifest.files.contains(where: { $0.flags & DepotManifest.customExecutableFlag != 0 }) {
                let file = cache.appendingPathComponent("\(depotID)_\(manifestGID).manifest")
                _ = try SteamInstallFiles.confined(file, to: cache.deletingLastPathComponent())
                try FileManager.default.createDirectory(at: cache, withIntermediateDirectories: true)
                let existing = (try? file.resourceValues(forKeys: [.fileSizeKey]))?.fileSize
                if existing != payload.count { try payload.write(to: file, options: .atomic) }
            }
            return manifest
        }
        throw lastError
    }

    private nonisolated static func parseManifest(_ raw: Data, depotID: UInt32, manifestGID: UInt64, key: Data) throws -> DepotManifest {
        try parseManifestKeepingPayload(raw, depotID: depotID, manifestGID: manifestGID, key: key).0
    }

    /// The manifest and the binary manifest bytes it was parsed from (unzipped, decrypted).
    private nonisolated static func parseManifestKeepingPayload(_ raw: Data, depotID: UInt32, manifestGID: UInt64,
                                                                key: Data) throws -> (DepotManifest, Data) {
        // Content servers deliver the manifest as a single-entry ZIP.
        let payload = raw.starts(with: [0x50, 0x4B]) ? try unzipSingleFile(raw) : raw
        if let plain = try? DepotManifest.parse(depotID: depotID, manifestGID: manifestGID, data: payload, depotKey: key),
           !plain.files.isEmpty {
            return (plain, payload)
        }
        // Older depots encrypt the whole manifest with the depot key.
        let decrypted = try ContentDecryptor.decryptChunk(encryptedData: payload, depotKey: key)
        let inflated = (try? ContentDecryptor.decompressChunk(compressedData: decrypted, expectedSize: 0)) ?? decrypted
        return (try DepotManifest.parse(depotID: depotID, manifestGID: manifestGID, data: inflated, depotKey: key), inflated)
    }

    /// steamapps/depotcache while an install runs.
    private var depotCache: URL?

    /// Extract the single deflated entry from a manifest ZIP. No zip lib needed —
    /// parse the local file header and inflate the raw deflate stream.
    nonisolated static func unzipSingleFile(_ data: Data) throws -> Data {
        let data = Data(data)  // zero-based indices
        guard data.count > 30,
              data[0] == 0x50, data[1] == 0x4B, data[2] == 0x03, data[3] == 0x04 else {
            throw SteamError.manifestFetchFailed("Not a zip")
        }
        func u16(_ o: Int) -> Int { Int(data[o]) | Int(data[o + 1]) << 8 }
        func u32(_ o: Int) -> Int { Int(data[o]) | Int(data[o+1]) << 8 | Int(data[o+2]) << 16 | Int(data[o+3]) << 24 }
        let method = u16(8)
        let compSize = u32(18)
        let uncompSize = u32(22)
        let nameLen = u16(26), extraLen = u16(28)
        let start = 30 + nameLen + extraLen
        guard start + compSize <= data.count, method == 0 || method == 8,
              uncompSize <= ContentDecryptor.maximumChunkBytes * 4 else {
            throw SteamError.manifestFetchFailed("Bad zip entry (method \(method))")
        }
        let entry = data.subdata(in: start..<(start + compSize))
        if method == 0 { return entry }

        // Zip stores raw deflate — inflate with zlib, negative windowBits
        var strm = z_stream()
        let cap = max(uncompSize, 1024)
        var out = Data(count: cap)
        var n = -1
        entry.withUnsafeBytes { src in
            out.withUnsafeMutableBytes { dst in
                strm.next_in = UnsafeMutablePointer(mutating: src.bindMemory(to: UInt8.self).baseAddress)
                strm.avail_in = UInt32(entry.count)
                strm.next_out = dst.bindMemory(to: UInt8.self).baseAddress
                strm.avail_out = UInt32(cap)
                guard inflateInit2_(&strm, -15, ZLIB_VERSION, Int32(MemoryLayout<z_stream>.size)) == Z_OK else { return }
                let r = inflate(&strm, Z_FINISH)
                inflateEnd(&strm)
                if r == Z_STREAM_END { n = Int(strm.total_out) }
            }
        }
        guard n >= 0 else { throw SteamError.decompressionFailed }
        out.count = n
        return out
    }

    // MARK: - Depot Key

    private func depotKey(depotID: UInt32, appID: UInt32) async throws -> Data {
        if let cached = depotKeys[depotID] { return cached }
        try await session.ensureConnected()

        var request = CMsgClientGetDepotDecryptionKey()
        request.depotID = depotID
        request.appID = appID

        let response = try await session.sendAndWait(
            eMsg: .clientGetDepotDecryptionKey,
            body: request.serialize(),
            responseEMsg: .clientGetDepotDecryptionKeyResponse,
            timeout: 15
        )

        let keyResponse = try CMsgClientGetDepotDecryptionKeyResponse.deserialize(from: response.body)
        // Steam only issues keys for depots this account owns.
        guard EResult(rawValue: UInt32(keyResponse.eresult))?.isSuccess == true,
              keyResponse.depotEncryptionKey.count == 32 else {
            SteamLog.event("[steam-depot] depot-key refused app=\(appID) depot=\(depotID) eresult=\(keyResponse.eresult)")
            throw SteamError.depotKeyNotFound(depotID)
        }

        depotKeys[depotID] = keyResponse.depotEncryptionKey
        return keyResponse.depotEncryptionKey
    }

    // MARK: - Manifest Request Code

    private func manifestRequestCode(depotID: UInt32, appID: UInt32, manifestGID: UInt64) async throws -> UInt64 {
        try await session.ensureConnected()
        var encoder = ProtobufEncoder()
        encoder.writeUInt32(fieldNumber: 1, value: appID)
        encoder.writeUInt32(fieldNumber: 2, value: depotID)
        encoder.writeUInt64(fieldNumber: 3, value: manifestGID)

        let responseData = try await session.callServiceMethod(
            method: .getManifestRequestCode,
            body: encoder.data,
            timeout: 15
        )

        var decoder = ProtobufDecoder(responseData)
        while let tag = try decoder.readTag() {
            if tag.fieldNumber == 1 {
                // manifest_request_code is fixed64 on the wire
                return tag.wireType == .fixed64 ? try decoder.readFixed64() : try decoder.readVarint()
            }
            try decoder.skip(wireType: tag.wireType)
        }

        return 0 // No request code needed (older depots)
    }

    // MARK: - CDN Discovery + Auth

    /// Content server discovery via the public Web API
    /// (IContentServerDirectoryService/GetServersForSteamPipe). No account
    /// token is attached; the directory does not require one.
    enum ServerEligibility: String { case usable, noHTTPS = "no-https", proxyOnly = "proxy-only", restricted = "app-restricted" }

    /// Directory fields as served by GetServersForSteamPipe: https_support
    /// ("mandatory", "optional", "unavailable"), use_as_proxy, and an optional
    /// allowed_app_ids restriction.
    nonisolated static func serverEligibility(_ server: [String: Any], appID: UInt32) -> ServerEligibility {
        if let https = (server["https_support"] as? String)?.lowercased(), https != "mandatory", https != "optional" {
            return .noHTTPS
        }
        if (server["use_as_proxy"] as? Bool) == true || (server["use_as_proxy"] as? NSNumber)?.boolValue == true {
            return .proxyOnly
        }
        if let allowed = server["allowed_app_ids"] as? [Any], !allowed.isEmpty,
           !allowed.contains(where: { ($0 as? NSNumber)?.uint32Value == appID || ($0 as? String) == String(appID) }) {
            return .restricted
        }
        return .usable
    }

    private func contentServers(appID: UInt32, http: URLSession) async throws -> [String] {
        var hosts: [String] = []
        // A regional directory can offer only HTTP-only edges. Ask the default
        // and alternate cells for alternatives, with a finite request budget.
        for cell in Self.directoryCells(session.cellID) {
            try Task.checkCancellation()
            do {
                guard let url = URL(string: "https://api.steampowered.com/IContentServerDirectoryService/GetServersForSteamPipe/v1/?cell_id=\(cell)&max_servers=20") else {
                    throw SteamError.chunkDownloadFailed("Bad content directory URL")
                }
                var request = URLRequest(url: url)
                request.timeoutInterval = 12
                let (data, response) = try await http.data(for: request)
                guard let http = response as? HTTPURLResponse, (200...299).contains(http.statusCode) else {
                    throw HTTPFailure(status: (response as? HTTPURLResponse)?.statusCode ?? 0)
                }
                guard let json = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let resp = json["response"] as? [String: Any],
                      let servers = resp["servers"] as? [[String: Any]] else {
                    throw SteamError.chunkDownloadFailed("Content directory returned unexpected data")
                }
                var added = 0
                for server in servers.prefix(20) {
                    let virtual = (server["vhost"] as? String) ?? ""
                    let host = (virtual.isEmpty ? (server["host"] as? String ?? "") : virtual).lowercased()
                    guard Self.usableContentHost(host) else {
                        SteamLog.event("[steam-cdn] excluded cell=\(cell) reason=invalid-host")
                        continue
                    }
                    let eligibility = Self.serverEligibility(server, appID: appID)
                    guard eligibility == .usable else {
                        SteamLog.event("[steam-cdn] excluded cell=\(cell) host=\(host) reason=\(eligibility.rawValue)")
                        continue
                    }
                    let entry = "https://\(host)"
                    if !hosts.contains(entry) { hosts.append(entry); added += 1 }
                }
                SteamLog.event("[steam-cdn] directory cell=\(cell) offered=\(servers.count) added=\(added) usable=\(hosts.count)")
            } catch is CancellationError {
                throw CancellationError()
            } catch {
                if Task.isCancelled || (error as NSError).domain == NSURLErrorDomain && (error as NSError).code == NSURLErrorCancelled {
                    throw CancellationError()
                }
                if SteamNetworkFailure.isResourceExhaustion(error) { throw error }
                SteamLog.event("[steam-cdn] directory failed cell=\(cell) reason=\(Self.failureReason(error))")
            }
            if hosts.count >= hostPoolSize { break }
        }
        let fallback = "https://steampipe.akamaized.net"
        if !hosts.contains(fallback) { hosts.append(fallback) }
        SteamLog.event("[steam-cdn] pool discovered=\(hosts.count) selected=\(min(hostPoolSize, hosts.count))")
        return hosts
    }

    nonisolated static func directoryCells(_ preferred: UInt32) -> [UInt32] {
        var cells: [UInt32] = []
        for cell in [preferred, 0, 1] where !cells.contains(cell) { cells.append(cell) }
        return cells
    }

    nonisolated static func contentPool(_ hosts: [String], maximum: Int) -> [String] {
        guard maximum > 0 else { return [] }
        let fallback = "https://steampipe.akamaized.net"
        var pool = Array(hosts.prefix(maximum))
        if hosts.contains(fallback), !pool.contains(fallback) { pool[pool.count - 1] = fallback }
        return pool
    }

    /// Hosts come only from Steam's HTTPS directory. Regional CDN partners need
    /// not use Valve domain suffixes; accept plain DNS names on the standard port.
    nonisolated static func usableContentHost(_ host: String) -> Bool {
        guard host.utf8.count <= 253, !host.lowercased().contains("lancache") else { return false }
        let labels = host.split(separator: ".", omittingEmptySubsequences: false)
        guard labels.count >= 2, let suffix = labels.last,
              suffix.utf8.contains(where: { (65...90).contains($0) || (97...122).contains($0) }) else { return false }
        return labels.allSatisfy { label in
            !label.isEmpty && label.utf8.count <= 63 && label.first != "-" && label.last != "-"
                && label.utf8.allSatisfy { (65...90).contains($0) || (97...122).contains($0) || (48...57).contains($0) || $0 == 45 }
        }
    }

    /// Unified-service GetCDNAuthToken → "?auth=…" query fragment for this
    /// depot on this host. An empty token is normal outside regional edge
    /// networks. Cached per depot and host.
    private func cdnAuthFragment(depotID: UInt32, appID: UInt32, host: String) async -> String {
        let cacheKey = "\(depotID)|\(host)"
        if let cached = cdnAuthTokens[cacheKey] { return cached }

        // host_name must be the bare hostname, not the https:// URL
        let bareHost = URL(string: host)?.host ?? host

        var encoder = ProtobufEncoder()
        encoder.writeUInt32(fieldNumber: 1, value: depotID)  // depot_id = 1
        encoder.writeString(fieldNumber: 2, value: bareHost) // host_name = 2
        encoder.writeUInt32(fieldNumber: 3, value: appID)    // app_id = 3

        do {
            try await session.ensureConnected()
            let responseData = try await session.callServiceMethod(
                method: .getCDNAuthToken,
                body: encoder.data,
                timeout: 10
            )
            var decoder = ProtobufDecoder(responseData)
            var token = ""
            while let tag = try decoder.readTag() {
                if tag.fieldNumber == 1 { token = try decoder.readString() } else { try decoder.skip(wireType: tag.wireType) }
            }
            let fragment = token.isEmpty ? "" : (token.hasPrefix("?") || token.hasPrefix("&") ? token : "?auth=\(token)")
            cdnAuthTokens[cacheKey] = fragment
            return fragment
        } catch {
            SteamLog.event("[steam-cdn] authorization failed host=\(bareHost) reason=\(Self.failureReason(error))")
            cdnAuthTokens[cacheKey] = ""
            return ""
        }
    }
}

/// Per-install content-server health. Chunks start on different servers
/// (spreading load) and servers that keep failing move to the back of every
/// chunk's rotation, instead of each chunk rediscovering a bad server.
final class ContentHostHealth: @unchecked Sendable {
    private let lock = NSLock()
    private var failures: [String: Int] = [:]
    private var reported = 0

    func order(_ hosts: [String], seed: Int) -> [String] {
        guard !hosts.isEmpty else { return hosts }
        let rotated = (0..<hosts.count).map { hosts[($0 + seed) % hosts.count] }
        lock.lock(); let counts = failures; lock.unlock()
        return rotated.enumerated()
            .sorted { ((counts[$0.element] ?? 0), $0.offset) < ((counts[$1.element] ?? 0), $1.offset) }
            .map(\.element)
    }

    func recordFailure(_ host: String, reason: String) {
        lock.lock()
        failures[host, default: 0] += 1
        let count = failures[host]!
        let report = (count == 1 || count == 3) && reported < 12
        if report { reported += 1 }
        lock.unlock()
        if report {
            let server = host.replacingOccurrences(of: "https://", with: "")
            DispatchQueue.main.async { SteamLog.event("[steam-cdn] request failed host=\(server) failures=\(count) reason=\(reason)") }
        }
    }

    func recordSuccess(_ host: String) {
        lock.lock()
        if let count = failures[host], count > 0 { failures[host] = count - 1 }
        lock.unlock()
    }
}

extension DepotManifest {
    nonisolated func snapshot() -> SteamManifestSnapshot {
        SteamManifestSnapshot(
            depotID: depotID,
            manifestGID: manifestGID,
            totalUncompressedSize: totalUncompressedSize,
            totalCompressedSize: totalCompressedSize,
            files: files.map { file in
                SteamManifestSnapshot.File(
                    filename: file.filename,
                    size: file.size,
                    flags: file.flags,
                    chunks: file.chunks.map { chunk in
                        SteamManifestSnapshot.Chunk(
                            sha: chunk.sha,
                            crc: chunk.crc,
                            offset: chunk.offset,
                            compressedSize: chunk.compressedSize,
                            uncompressedSize: chunk.uncompressedSize
                        )
                    }
                )
            }
        )
    }
}

/// Append-only record of completed chunks for one depot manifest. Lines are
/// hexadecimal work-item keys. A lost tail only causes those chunks to be
/// fetched again.
final class JournalWriter {
    private let handle: FileHandle
    private var buffer = ""
    private var pending = 0
    private var closed = false

    init(url: URL) throws {
        let fd = open(url.path, O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0o644)
        guard fd >= 0 else { throw SteamError.chunkDownloadFailed("Cannot open the download journal (errno \(errno)).") }
        handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        // A previous attempt killed mid-write can leave a partial last line;
        // start on a fresh line so the first new key is not glued onto it.
        let end = try handle.seekToEnd()
        if end > 0 {
            try handle.seek(toOffset: end - 1)
            if try handle.read(upToCount: 1) != Data([0x0A]) { buffer = "\n" }
            try handle.seekToEnd()
        }
    }

    func append(_ key: UInt64) throws {
        buffer += String(key, radix: 16) + "\n"
        pending += 1
        if pending >= 64 { try flush() }
    }

    func flush() throws {
        guard !buffer.isEmpty else { return }
        try handle.write(contentsOf: Data(buffer.utf8))
        buffer = ""; pending = 0
    }

    func close() throws {
        guard !closed else { return }
        try flush()
        try handle.close()
        closed = true
    }

    static func load(_ url: URL) -> Set<UInt64> {
        guard let text = try? String(contentsOf: url, encoding: .utf8) else { return [] }
        var keys = Set<UInt64>()
        for line in text.split(separator: "\n") { if let key = UInt64(line, radix: 16) { keys.insert(key) } }
        return keys
    }
}
