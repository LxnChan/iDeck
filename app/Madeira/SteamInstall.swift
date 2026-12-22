// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright 2026 125hz
// Madeira Converter Exception: see LICENSE-EXCEPTION.md

import Foundation

// Where Madeira's own Steam downloads live, and how one is read and removed
// (docs/STEAM_LIBRARY.md). Foundation only, so tests/host/check-steam-library.py
// compiles this file as it is.
//
// A download goes into Madeira Dock's own Steam library folder,
// C:\Program Files (x86)\Steam\steamapps, as `common/<installdir>` plus Steam's
// `appmanifest_<appid>.acf` install record. That is exactly the layout
// Madeira Dock's discovery (MadeiraDock.games) reads and Valve's client, which
// Dock starts the game through, understands: a game is "installed" for Dock
// once its record says so, and the record is written last.

enum SteamInstallPaths {
    /// The library folder, relative to drive_c (the value `DockGame.library` has).
    static let libraryRelative = "Program Files (x86)/Steam/steamapps"

    static func steamApps(drive: URL) -> URL { drive.appendingPathComponent(libraryRelative, isDirectory: true) }
    static func common(drive: URL) -> URL { steamApps(drive: drive).appendingPathComponent("common", isDirectory: true) }

    /// Whether an install (its drive-relative library folder) is in the library
    /// Madeira downloads into, and so can be updated or removed here.
    static func isManaged(library: String) -> Bool {
        library.caseInsensitiveCompare(libraryRelative) == .orderedSame || DrivePaths.shared.isManagedLibrary(library)
    }
}

/// Stored internally before game files change; contains public chunk hashes,
/// install paths and sizes, never depot keys or account credentials.
enum SteamInstallRecovery {
    struct Chunk: Codable, Sendable { var offset: UInt64; var length: UInt32; var sha: Data }
    struct File: Codable, Sendable { var relative: String; var size: UInt64; var chunks: [Chunk] }
    struct Snapshot: Codable, Sendable {
        var version = 1
        var library: String
        var folder: String
        var files: [File]
    }
    struct Audit: Equatable, Sendable { var verified = 0; var damagedOrMissing = 0 }
    struct Progress: Equatable, Sendable {
        var checkedBytes: UInt64 = 0
        var totalBytes: UInt64 = 0
        var checkedChunks = 0
        var totalChunks = 0
        var fraction: Double {
            totalBytes > 0 ? min(1, Double(checkedBytes) / Double(totalBytes)) : 1
        }
    }
    nonisolated static func save(_ snapshot: Snapshot, at url: URL) throws {
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        let encoder = PropertyListEncoder()
        encoder.outputFormat = .binary
        try encoder.encode(snapshot).write(to: url, options: .atomic)
    }
    nonisolated static func audit(at url: URL, library: String, steamApps: URL,
                                  checkStorage: () throws -> Void, hash: (Data) -> Data,
                                  progress: (Progress) -> Void = { _ in }) throws -> Audit {
        let source = URL(fileURLWithPath: url.path)
        guard (try source.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? Int.max) <= 64 << 20 else {
            throw SteamFileError.invalid("Recovery information is too large. Resume to verify the download with Steam.")
        }
        let snapshot = try PropertyListDecoder().decode(Snapshot.self, from: Data(contentsOf: source))
        guard snapshot.version == 1, snapshot.library == library,
              SteamInstallFiles.safeFolderName(snapshot.folder) == snapshot.folder else {
            throw SteamFileError.invalid("Recovery information is invalid. Resume to verify the download with Steam.")
        }
        var result = Audit(), folded: [String: String] = [:]
        var status = Progress()
        for file in snapshot.files {
            try Task.checkCancellation()
            status.totalChunks += file.chunks.count
            for chunk in file.chunks { status.totalBytes += UInt64(chunk.length) }
        }
        progress(status)
        var lastReport = ProcessInfo.processInfo.systemUptime
        let root = steamApps.resolvingSymlinksInPath().standardizedFileURL
        let install = root.appendingPathComponent("common/" + snapshot.folder)
        for file in snapshot.files {
            try Task.checkCancellation()
            try checkStorage()
            guard let relative = SteamInstallFiles.safeRelativePath(file.relative, folded: &folded) else {
                throw SteamFileError.invalid("An unsafe recovery path was rejected.")
            }
            let target = try SteamInstallFiles.confined(install.appendingPathComponent(relative), to: root)
            for chunk in file.chunks {
                try Task.checkCancellation()
                guard chunk.sha.count == 20, chunk.length > 0, chunk.length <= 32 << 20,
                      chunk.offset <= file.size, UInt64(chunk.length) <= file.size - chunk.offset else {
                    throw SteamFileError.invalid("Recovery chunk information is invalid.")
                }
                // FileHandle reads bridge through Foundation on Apple platforms.
                // Drain their temporary objects per chunk, rather than retaining
                // the whole audit's reads until this background task finishes.
                let matched: Bool
                #if canImport(ObjectiveC)
                matched = autoreleasepool { matches(chunk, at: target, hash: hash) }
                #else
                matched = matches(chunk, at: target, hash: hash)
                #endif
                if matched { result.verified += 1 }
                else { result.damagedOrMissing += 1 }
                status.checkedBytes += UInt64(chunk.length)
                status.checkedChunks += 1
                let now = ProcessInfo.processInfo.systemUptime
                if now - lastReport >= 0.2, status.checkedChunks < status.totalChunks {
                    progress(status)
                    lastReport = now
                }
            }
        }
        try checkStorage()
        progress(status)
        return result
    }
    nonisolated static func matches(_ chunk: Chunk, at url: URL, hash: (Data) -> Data) -> Bool {
        guard let handle = try? FileHandle(forReadingFrom: url) else { return false }
        defer { try? handle.close() }
        do {
            try handle.seek(toOffset: chunk.offset)
            var bytes = Data()
            while bytes.count < Int(chunk.length) {
                guard let next = try handle.read(upToCount: Int(chunk.length) - bytes.count), !next.isEmpty else { return false }
                bytes.append(next)
            }
            return hash(bytes) == chunk.sha
        } catch { return false }
    }
}

/// Parsed contents of an installed app's `appmanifest_<appid>.acf`, including
/// recorded depot manifests, shared depot owner records, and `CheckGuid` entries.
struct SteamInstallRecord: Equatable, Sendable {
    let appID: Int
    let buildID: Int?
    let sizeOnDisk: Int64?
    let stateFlags: UInt32
    let installDir: String?
    let installedDepots: [UInt32: UInt64]
    let installedDepotSizes: [UInt32: Int64]
    let sharedDepots: [UInt32: Int]
    let ownerManifests: [UInt32: UInt64]
    let ownerSizes: [UInt32: Int64]
    let customExecutables: [String]

    var hasRecordedDepots: Bool { !installedDepots.isEmpty || !sharedDepots.isEmpty }
    var isFullyInstalled: Bool { stateFlags & 4 != 0 }

    func manifestGID(for depotID: UInt32) -> UInt64? {
        installedDepots[depotID] ?? ownerManifests[depotID]
    }

    func depotSize(for depotID: UInt32) -> Int64? {
        installedDepotSizes[depotID] ?? ownerSizes[depotID]
    }
}

/// Summary of the difference between an installed build and a target Steam build.
struct SteamDeltaPlanSummary: Equatable, Sendable {
    var unchangedDepots: Int
    var changedDepots: Int
    var updatedFiles: Int
    var addedFiles: Int
    var removedFiles: Int
    var unchangedFiles: Int
    var totalChunks: Int
    var reusedInPlaceChunks: Int
    var relocatedChunks: Int
    var downloadChunks: Int
    var fullInstallBytes: UInt64
    var downloadCompressedBytes: UInt64
    var downloadUncompressedBytes: UInt64
    var reusedBytes: UInt64
    var stagingBytesRequired: UInt64
    var exactFromManifest: Bool

    var reusedFraction: Double {
        let total = reusedBytes.addingReportingOverflow(downloadUncompressedBytes)
        let denom = total.overflow ? UInt64.max : total.partialValue
        return denom > 0 ? min(1, Double(reusedBytes) / Double(denom)) : 0
    }
}

/// Result of checking one installed Steam game for updates.
struct SteamUpdateStatus: Equatable, Sendable {
    enum Reason: String, Equatable, Sendable {
        case buildChanged
        case depotChanged
        case missingDepot
    }

    var appID: Int
    var installedBuild: Int?
    var availableBuild: Int?
    var changedDepots: [UInt32] = []
    var unchangedDepots: [UInt32] = []
    var reasons: [Reason] = []
    var checkedAt: Date
    var deltaPlan: SteamDeltaPlanSummary?

    var hasUpdate: Bool { !reasons.isEmpty }
}

/// Pure comparison logic between a local `appmanifest_<appid>.acf` record and
/// the latest selected depot list from Steam PICS.
enum SteamUpdateDetector {
    nonisolated static func compare(record: SteamInstallRecord,
                                    availableBuild: Int?,
                                    targetDepots: [(depotID: UInt32, manifestGID: UInt64)],
                                    checkedAt: Date = Date()) -> SteamUpdateStatus {
        var changed: [UInt32] = []
        var unchanged: [UInt32] = []
        var reasons: [SteamUpdateStatus.Reason] = []
        let installedBuild = record.buildID
        let normalizedAvailable = (availableBuild ?? 0) > 0 ? availableBuild : nil

        if record.hasRecordedDepots, !targetDepots.isEmpty {
            var sawDepotChange = false
            var sawMissingDepot = false
            for depot in targetDepots.sorted(by: { $0.depotID < $1.depotID }) {
                if let installedGID = record.manifestGID(for: depot.depotID) {
                    if installedGID == depot.manifestGID {
                        unchanged.append(depot.depotID)
                    } else {
                        changed.append(depot.depotID)
                        sawDepotChange = true
                    }
                } else {
                    changed.append(depot.depotID)
                    sawMissingDepot = true
                }
            }
            if sawDepotChange { reasons.append(.depotChanged) }
            if sawMissingDepot { reasons.append(.missingDepot) }
            if !reasons.isEmpty, let installedBuild, let normalizedAvailable,
               installedBuild > 0, normalizedAvailable != installedBuild {
                reasons.insert(.buildChanged, at: 0)
            }
        } else {
            if let installedBuild, let normalizedAvailable,
               installedBuild > 0, normalizedAvailable > installedBuild {
                reasons.append(.buildChanged)
                changed = targetDepots.map(\.depotID).sorted()
            } else {
                unchanged = targetDepots.map(\.depotID).sorted()
            }
        }

        return SteamUpdateStatus(appID: record.appID,
                                 installedBuild: installedBuild,
                                 availableBuild: normalizedAvailable,
                                 changedDepots: changed,
                                 unchangedDepots: unchanged,
                                 reasons: reasons,
                                 checkedAt: checkedAt,
                                 deltaPlan: nil)
    }
}

/// Compact internal snapshot of one parsed depot manifest. Stores only public
/// paths, sizes, flags, and chunk hashes — never depot keys or account credentials.
struct SteamManifestSnapshot: Equatable, Sendable {
    struct Chunk: Equatable, Sendable {
        var sha: Data
        var crc: UInt32
        var offset: UInt64
        var compressedSize: UInt32
        var uncompressedSize: UInt32
    }

    struct File: Equatable, Sendable {
        var filename: String
        var size: UInt64
        var flags: UInt32
        var chunks: [Chunk]
        var isDirectory: Bool { flags & 0x40 != 0 }
    }

    var depotID: UInt32
    var manifestGID: UInt64
    var totalUncompressedSize: UInt64
    var totalCompressedSize: UInt64
    var files: [File]

    private static let magic = Data("IDMC0001".utf8)
    static let maxSnapshotBytes = 64 << 20
    private static let maxFiles = 500_000
    private static let maxChunks = 5_000_000
    private static let maxPathBytes = 4096
    private static let maxChunkLength: UInt32 = 32 << 20

    nonisolated static func fileName(depotID: UInt32, manifestGID: UInt64) -> String {
        "\(depotID)_\(manifestGID).snap"
    }

    nonisolated static func fileURL(in cacheDir: URL, depotID: UInt32, manifestGID: UInt64) -> URL {
        cacheDir.appendingPathComponent(fileName(depotID: depotID, manifestGID: manifestGID))
    }

    nonisolated func encode() throws -> Data {
        guard files.count <= Self.maxFiles else {
            throw SteamFileError.invalid("Manifest snapshot has too many files.")
        }
        var data = Data()
        data.append(Self.magic)
        appendUInt32(depotID, to: &data)
        appendUInt64(manifestGID, to: &data)
        appendUInt32(UInt32(files.count), to: &data)
        appendUInt64(totalUncompressedSize, to: &data)
        appendUInt64(totalCompressedSize, to: &data)
        var totalChunks = 0
        for file in files {
            let path = Data(file.filename.utf8)
            guard path.count <= Int(UInt16.max), path.count <= Self.maxPathBytes else {
                throw SteamFileError.invalid("Manifest snapshot path is too long.")
            }
            guard file.chunks.count <= Self.maxChunks - totalChunks else {
                throw SteamFileError.invalid("Manifest snapshot has too many chunks.")
            }
            totalChunks += file.chunks.count
            appendUInt16(UInt16(path.count), to: &data)
            data.append(path)
            appendUInt64(file.size, to: &data)
            appendUInt32(file.flags, to: &data)
            appendUInt32(UInt32(file.chunks.count), to: &data)
            for chunk in file.chunks {
                guard chunk.sha.count == 20, chunk.uncompressedSize <= Self.maxChunkLength,
                      chunk.offset <= file.size, UInt64(chunk.uncompressedSize) <= file.size - chunk.offset else {
                    throw SteamFileError.invalid("Manifest snapshot chunk is invalid.")
                }
                data.append(chunk.sha)
                appendUInt32(chunk.crc, to: &data)
                appendUInt64(chunk.offset, to: &data)
                appendUInt32(chunk.compressedSize, to: &data)
                appendUInt32(chunk.uncompressedSize, to: &data)
            }
            if data.count > Self.maxSnapshotBytes {
                throw SteamFileError.invalid("Manifest snapshot is too large.")
            }
        }
        return data
    }

    nonisolated static func decode(_ data: Data, expectedDepotID: UInt32? = nil,
                                   expectedManifestGID: UInt64? = nil) throws -> SteamManifestSnapshot {
        guard data.count >= 40, data.count <= maxSnapshotBytes else {
            throw SteamFileError.invalid("Manifest snapshot size is invalid.")
        }
        let bytes = Array(data)
        guard Data(bytes[0..<8]) == magic else {
            throw SteamFileError.invalid("Manifest snapshot format is invalid.")
        }
        var cursor = 8
        func need(_ count: Int) throws {
            guard count >= 0, count <= bytes.count - cursor else {
                throw SteamFileError.invalid("Manifest snapshot is truncated.")
            }
        }
        func readU16() throws -> UInt16 {
            try need(2)
            let value = UInt16(bytes[cursor]) | (UInt16(bytes[cursor + 1]) << 8)
            cursor += 2
            return value
        }
        func readU32() throws -> UInt32 {
            try need(4)
            var value: UInt32 = 0
            for i in 0..<4 { value |= UInt32(bytes[cursor + i]) << (i * 8) }
            cursor += 4
            return value
        }
        func readU64() throws -> UInt64 {
            try need(8)
            var value: UInt64 = 0
            for i in 0..<8 { value |= UInt64(bytes[cursor + i]) << (i * 8) }
            cursor += 8
            return value
        }
        let depotID = try readU32()
        let manifestGID = try readU64()
        let fileCount = Int(try readU32())
        let totalUncompressed = try readU64()
        let totalCompressed = try readU64()
        if let expectedDepotID, depotID != expectedDepotID {
            throw SteamFileError.invalid("Manifest snapshot depot mismatch.")
        }
        if let expectedManifestGID, manifestGID != expectedManifestGID {
            throw SteamFileError.invalid("Manifest snapshot version mismatch.")
        }
        guard fileCount <= maxFiles else {
            throw SteamFileError.invalid("Manifest snapshot has too many files.")
        }
        var files: [File] = []
        files.reserveCapacity(min(fileCount, 4096))
        var totalChunks = 0
        for _ in 0..<fileCount {
            let pathLen = Int(try readU16())
            guard pathLen > 0, pathLen <= maxPathBytes else {
                throw SteamFileError.invalid("Manifest snapshot path length is invalid.")
            }
            try need(pathLen)
            guard let filename = String(bytes: bytes[cursor..<(cursor + pathLen)], encoding: .utf8) else {
                throw SteamFileError.invalid("Manifest snapshot path is not UTF-8.")
            }
            cursor += pathLen
            let size = try readU64()
            let flags = try readU32()
            let chunkCount = Int(try readU32())
            guard chunkCount <= maxChunks - totalChunks else {
                throw SteamFileError.invalid("Manifest snapshot has too many chunks.")
            }
            totalChunks += chunkCount
            var chunks: [Chunk] = []
            chunks.reserveCapacity(min(chunkCount, 1024))
            for _ in 0..<chunkCount {
                try need(40)
                let sha = Data(bytes[cursor..<(cursor + 20)])
                cursor += 20
                let crc = try readU32()
                let offset = try readU64()
                let compressedSize = try readU32()
                let uncompressedSize = try readU32()
                guard uncompressedSize <= maxChunkLength,
                      offset <= size, UInt64(uncompressedSize) <= size - offset else {
                    throw SteamFileError.invalid("Manifest snapshot chunk bounds are invalid.")
                }
                chunks.append(Chunk(sha: sha, crc: crc, offset: offset,
                                    compressedSize: compressedSize, uncompressedSize: uncompressedSize))
            }
            files.append(File(filename: filename, size: size, flags: flags, chunks: chunks))
        }
        guard cursor == bytes.count else {
            throw SteamFileError.invalid("Manifest snapshot has unexpected trailing data.")
        }
        return SteamManifestSnapshot(depotID: depotID, manifestGID: manifestGID,
                                     totalUncompressedSize: totalUncompressed,
                                     totalCompressedSize: totalCompressed, files: files)
    }

    nonisolated func save(to cacheDir: URL) throws {
        try FileManager.default.createDirectory(at: cacheDir, withIntermediateDirectories: true)
        let url = Self.fileURL(in: cacheDir, depotID: depotID, manifestGID: manifestGID)
        let payload = try encode()
        try payload.write(to: url, options: .atomic)
    }

    nonisolated static func load(from cacheDir: URL, depotID: UInt32, manifestGID: UInt64) -> SteamManifestSnapshot? {
        let url = fileURL(in: cacheDir, depotID: depotID, manifestGID: manifestGID)
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: url.path),
              attrs[.type] as? FileAttributeType != .typeSymbolicLink,
              let size = (attrs[.size] as? NSNumber)?.intValue, size > 0, size <= maxSnapshotBytes,
              let data = try? Data(contentsOf: url) else { return nil }
        return try? decode(data, expectedDepotID: depotID, expectedManifestGID: manifestGID)
    }

    nonisolated static func prune(cacheDir: URL, keeping names: Set<String>) {
        let fm = FileManager.default
        guard let entries = try? fm.contentsOfDirectory(atPath: cacheDir.path) else { return }
        for name in entries where name.hasSuffix(".snap") && !names.contains(name) {
            try? fm.removeItem(at: cacheDir.appendingPathComponent(name))
        }
    }

    nonisolated private func appendUInt16(_ value: UInt16, to data: inout Data) {
        data.append(UInt8(truncatingIfNeeded: value))
        data.append(UInt8(truncatingIfNeeded: value >> 8))
    }

    nonisolated private func appendUInt32(_ value: UInt32, to data: inout Data) {
        for i in 0..<4 { data.append(UInt8(truncatingIfNeeded: value >> (i * 8))) }
    }

    nonisolated private func appendUInt64(_ value: UInt64, to data: inout Data) {
        for i in 0..<8 { data.append(UInt8(truncatingIfNeeded: value >> (i * 8))) }
    }
}

enum SteamInstallFiles {
    /// A manifest path may be safe while an existing directory or file at that
    /// path is a link. Refuse those links before modifying an installation.
    nonisolated static func confined(_ url: URL, to root: URL) throws -> URL {
        let base = root.standardizedFileURL, target = url.standardizedFileURL
        guard target.path.hasPrefix(base.path + "/") else { throw SteamFileError.invalid("The install path leaves its library.") }
        let relative = String(target.path.dropFirst(base.path.count + 1))
        var current = base
        for part in relative.split(separator: "/") {
            current.appendPathComponent(String(part))
            if let attrs = try? FileManager.default.attributesOfItem(atPath: current.path),
               attrs[.type] as? FileAttributeType == .typeSymbolicLink {
                throw SteamFileError.invalid("An install path contains a symbolic link. Move that link aside before downloading or removing the game.")
            }
        }
        guard target.resolvingSymlinksInPath().path.hasPrefix(base.resolvingSymlinksInPath().path + "/") else {
            throw SteamFileError.invalid("The install path leaves its library.")
        }
        return target
    }
    /// The `buildid` the install record of an app states, or nil when there is
    /// no readable record.
    static func buildID(appID: Int, steamApps: URL) -> Int? {
        guard let state = record(appID: appID, steamApps: steamApps) else { return nil }
        return state["buildid"]?.string.flatMap { Int($0) }
    }

    /// The install size the record states (`SizeOnDisk`, bytes), or nil.
    static func sizeOnDisk(appID: Int, steamApps: URL) -> Int64? {
        guard let state = record(appID: appID, steamApps: steamApps),
              let size = state["SizeOnDisk"]?.string.flatMap({ Int64($0) }), size > 0 else { return nil }
        return size
    }

    /// Full parsed install record, including recorded depot manifest GIDs and
    /// owner records for shared depots.
    nonisolated static func installRecord(appID: Int, steamApps: URL) -> SteamInstallRecord? {
        guard let state = record(appID: appID, steamApps: steamApps) else { return nil }
        let build = state["buildid"]?.string.flatMap { Int($0) }
        let size = state["SizeOnDisk"]?.string.flatMap { Int64($0) }.flatMap { $0 > 0 ? $0 : nil }
        let flags = state["StateFlags"]?.string.flatMap { UInt32($0) } ?? 0
        let installDir = state["installdir"]?.string
        var installedDepots: [UInt32: UInt64] = [:]
        var installedSizes: [UInt32: Int64] = [:]
        for (key, value) in (state["InstalledDepots"]?.fields ?? [:]).prefix(256) {
            guard let depotID = UInt32(key), depotID > 0 else { continue }
            if let gid = value["manifest"]?.string.flatMap({ UInt64($0) }) {
                installedDepots[depotID] = gid
            }
            if let bytes = value["size"]?.string.flatMap({ Int64($0) }), bytes >= 0 {
                installedSizes[depotID] = bytes
            }
        }
        var sharedDepots: [UInt32: Int] = [:]
        var ownerManifests: [UInt32: UInt64] = [:]
        var ownerSizes: [UInt32: Int64] = [:]
        var ownerCache: [Int: SteamValue?] = [:]
        for (key, ownerValue) in (state["SharedDepots"]?.fields ?? [:]).sorted(by: { $0.key < $1.key }).prefix(64) {
            guard let depotID = UInt32(key), depotID > 0,
                  let ownerID = ownerValue.string.flatMap({ Int($0) }), ownerID > 0, ownerID != appID else { continue }
            sharedDepots[depotID] = ownerID
            let ownerState: SteamValue?
            if let cached = ownerCache[ownerID] {
                ownerState = cached
            } else {
                let loaded = record(appID: ownerID, steamApps: steamApps)
                ownerCache[ownerID] = loaded
                ownerState = loaded
            }
            if let depotEntry = ownerState?["InstalledDepots"]?[key] {
                if let gid = depotEntry["manifest"]?.string.flatMap({ UInt64($0) }) {
                    ownerManifests[depotID] = gid
                }
                if let bytes = depotEntry["size"]?.string.flatMap({ Int64($0) }), bytes >= 0 {
                    ownerSizes[depotID] = bytes
                }
            }
        }
        let customExecutables = (state["CheckGuid"]?.fields ?? [:])
            .compactMap { entry -> (Int, String)? in
                guard let idx = Int(entry.key), let value = entry.value.string, !value.isEmpty else { return nil }
                return (idx, value)
            }
            .sorted { $0.0 < $1.0 }
            .prefix(256)
            .map(\.1)
        return SteamInstallRecord(appID: appID, buildID: build, sizeOnDisk: size, stateFlags: flags,
                                  installDir: installDir, installedDepots: installedDepots,
                                  installedDepotSizes: installedSizes, sharedDepots: sharedDepots,
                                  ownerManifests: ownerManifests, ownerSizes: ownerSizes,
                                  customExecutables: customExecutables)
    }

    /// Removes an app's install: its folder under `common`, its record, its
    /// resume journal and the records of the apps that own its shared depots
    /// (those describe the same folder). Only paths strictly inside
    /// `steamApps/common` are removed.
    nonisolated static func delete(appID: Int, folderName: String, steamApps: URL) throws {
        let fm = FileManager.default
        _ = try confined(steamApps.appendingPathComponent("common/" + safeFolderName(folderName)), to: steamApps)
        _ = try confined(steamApps.appendingPathComponent("downloading/\(appID)"), to: steamApps)
        let common = steamApps.appendingPathComponent("common", isDirectory: true).resolvingSymlinksInPath().standardizedFileURL
        let folder = common.appendingPathComponent(safeFolderName(folderName)).resolvingSymlinksInPath().standardizedFileURL
        if folder.path.hasPrefix(common.path + "/"), folder.deletingLastPathComponent().path == common.path {
            try? fm.removeItem(at: folder)
        }
        let recordURL = steamApps.appendingPathComponent("appmanifest_\(appID).acf")
        if let state = record(appID: appID, steamApps: steamApps) {
            let shared = (state["SharedDepots"]?.fields ?? [:]).sorted(by: { $0.key < $1.key }).prefix(64)
            for (_, owner) in shared {
                guard let ownerID = owner.string.flatMap({ Int($0) }), ownerID > 0, ownerID != appID,
                      let ownerState = record(appID: ownerID, steamApps: steamApps),
                      let dir = ownerState["installdir"]?.string
                else { continue }
                // An owner in another folder (its own installdir) goes too when
                // it holds nothing but depots shared into this app.
                let mine = Set(shared.filter { $0.value.string == owner.string }.map { $0.key })
                let held = Set((ownerState["InstalledDepots"]?.fields ?? [:]).keys)
                guard safeFolderName(dir).caseInsensitiveCompare(safeFolderName(folderName)) == .orderedSame ||
                      held.isSubset(of: mine) else { continue }
                try? fm.removeItem(at: steamApps.appendingPathComponent("appmanifest_\(ownerID).acf"))
            }
        }
        try? fm.removeItem(at: recordURL)
        try? fm.removeItem(at: steamApps.appendingPathComponent("downloading/\(appID)", isDirectory: true))
    }

    /// Validates a manifest path and folds directory spelling to the first
    /// one seen (case-insensitively). Returns nil for anything that could
    /// escape the install folder.
    nonisolated static func safeRelativePath(_ name: String, folded: inout [String: String]) -> String? {
        let parts = name.replacingOccurrences(of: "\\", with: "/").split(separator: "/", omittingEmptySubsequences: true).map(String.init)
        guard !parts.isEmpty, parts.count <= 64, name.utf8.count < 1024,
              !parts.contains(where: { $0 == "." || $0 == ".." || $0.contains(":") ||
                  $0.unicodeScalars.contains(where: { $0.value < 0x20 }) }) else { return nil }
        var built: [String] = []
        for (index, part) in parts.enumerated() {
            if index == parts.count - 1 { built.append(part); break }
            let key = (built + [part]).joined(separator: "/").lowercased()
            if let existing = folded[key] {
                built = existing.split(separator: "/").map(String.init)
            } else {
                built.append(part)
                folded[key] = built.joined(separator: "/")
            }
        }
        return built.joined(separator: "/")
    }

    /// Install folders come from app metadata; keep them to one safe component.
    nonisolated static func safeFolderName(_ name: String) -> String {
        let cleaned = name.replacingOccurrences(of: "\\", with: "/").split(separator: "/").last.map(String.init) ?? ""
        guard !cleaned.isEmpty, cleaned != ".", cleaned != "..", !cleaned.contains(":"),
              !cleaned.unicodeScalars.contains(where: { $0.value < 0x20 }) else { return "app" }
        return cleaned
    }

    /// The `AppState` block of `appmanifest_<appid>.acf` when the file is
    /// readable, bounded, and names this app.
    private static func record(appID: Int, steamApps: URL) -> SteamValue? {
        let url = steamApps.appendingPathComponent("appmanifest_\(appID).acf")
        guard let data = try? Data(contentsOf: url), data.count <= 1 << 20,
              var parser = try? SteamKeyValues(data), let root = try? parser.read(),
              let state = root["AppState"], state["appid"]?.string == String(appID) else { return nil }
        return state
    }
}
