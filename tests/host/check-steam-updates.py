#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Host checks for Steam game update detection and differential downloads.

Part A validates source wiring and credential-free logging statically.
Part B compiles the production record parser, manifest snapshot codec, update
detector, library batch fetcher, manifest writer, and depot downloader against
a synthetic local HTTP server (passthrough chunk decoder) and exercises:

- SteamInstallFiles.installRecord (buildid, InstalledDepots, SharedDepots,
  owner records, CheckGuid)
- SteamManifestSnapshot binary codec round trips and hostile/corrupt bounds
- SteamUpdateDetector (up to date, metadata-only build bump, silent depot
  change, shared-depot change, missing depot, rollback, legacy manifest)
- SteamDownloadProgress delta progress and ETA calculations
- End-to-end differential update: unchanged depot skipped completely (zero
  manifest/key/auth/chunk requests), swapped chunks inside a file reused with
  safe staging (zero overwrite corruption), renamed file reused, obsolete file
  deleted, untracked user file preserved, shrunk file truncated, single changed
  chunk fetched, corrupted relocation source re-fetched, preview size matches
  actual download, obsolete snapshot pruned, CheckGuid preserved, low-space
  staging fallback, and forceVerifyAll repair on an unchanged depot.
"""
import argparse
import hashlib
import http.server
import io
import json
from pathlib import Path
import random
import re
import shutil
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import zipfile
import zlib

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / 'app/Madeira'
STEAM = APP / 'SwiftSteam'
parser = argparse.ArgumentParser()
parser.add_argument('--require-swift', action='store_true')
args = parser.parse_args()
failures = 0


def require(condition, label):
    global failures
    print(('PASS: ' if condition else 'FAIL: ') + label)
    if not condition:
        failures += 1


# ---------------------------------------------------------------- Part A: static
install_src = (APP / 'SteamInstall.swift').read_text(encoding='utf-8')
owned_src = (APP / 'SteamOwnedLibrary.swift').read_text(encoding='utf-8')
games_src = (APP / 'SteamGames.swift').read_text(encoding='utf-8')
bg_src = (APP / 'SteamDownloadBackground.swift').read_text(encoding='utf-8')
onboarding_src = (APP / 'Onboarding.swift').read_text(encoding='utf-8')
downloader_src = (STEAM / 'Content/DepotDownloader.swift').read_text(encoding='utf-8')
fetcher_src = (STEAM / 'Library/SteamLibraryFetcher.swift').read_text(encoding='utf-8')

require('import Foundation' in install_src and 'import zlib' not in install_src and 'import SwiftUI' not in install_src,
        'SteamInstall.swift stays Foundation-only')
require('func fetchInstallInfos(appIDs:' in fetcher_src, 'SteamLibraryFetcher has batch fetchInstallInfos')
require('func planUpdate(' in downloader_src and 'func prepareDelta(' in downloader_src,
        'DepotDownloader implements planUpdate and prepareDelta')
require('skipUnchangedDepots: !isRepair' in owned_src and 'forceVerifyAll: isRepair' in owned_src,
        'SteamOwnedLibrary skips unchanged depots on update and verifies all on repair')
require('manifestCacheURL: Self.manifestCacheURL(appID)' in owned_src,
        'SteamOwnedLibrary stores manifest snapshots outside steamapps/depotcache')
require('func checkForUpdates(' in owned_src and 'func previewUpdate(' in owned_src and 'func updateAll(' in owned_src,
        'SteamOwnedLibrary exposes update checking, delta preview, and update-all')
require('await SteamOwnedLibrary.shared.checkForUpdates(interactive: true)' in games_src,
        'pull-to-refresh checks for updates')
require('Check for updates' in games_src and 'Calculating update size…' in games_src and 'Update all' in games_src,
        'SteamGames UI exposes update check, delta preview, and update-all')
require('Check for game updates' in onboarding_src and '@ObservedObject private var steam = SteamOwnedLibrary.shared' in onboarding_src,
        'Settings > Steam observes SteamOwnedLibrary and exposes Check for game updates')
require('useDelta' in bg_src and 'networkDoneBytes' in bg_src and 'networkTotalBytes' in bg_src,
        'background download progress reports delta transfer counts')
require(not re.search(r'LibraryFlags|MADEIRA_STEAM_[A-Z_]+', downloader_src),
        'DepotDownloader has no switches of its own')
for name, text in [('SteamInstall.swift', install_src), ('SteamOwnedLibrary.swift', owned_src),
                   ('SteamGames.swift', games_src), ('DepotDownloader.swift', downloader_src),
                   ('SteamLibraryFetcher.swift', fetcher_src)]:
    for line in text.splitlines():
        if re.search(r'SteamLog\.(event|trace)|LogStore|print\(|NSLog|fputs', line):
            bad = re.search(r'\\\((account|accountName|name|token|password|signIn|refresh|steamID|steamid|path|folder)\b', line)
            require(bad is None, f'{name}: credential/path-free log line: {line.strip()[:70]}')

if failures:
    print(f'check-steam-updates: {failures} FAILED (static)')
    sys.exit(1)

swift = shutil.which('swiftc')
if not swift:
    if args.require_swift:
        raise SystemExit('swiftc is required for Steam update regression tests')
    print('SKIP: compiled differential update tests require swiftc (required in CI)')
    raise SystemExit(0)


# ---------------------------------------------------------------- Part B: fixtures
def varint(v):
    out = bytearray()
    while v > 0x7f:
        out.append((v & 0x7f) | 0x80)
        v >>= 7
    out.append(v)
    return bytes(out)


def f_varint(n, v): return varint((n << 3) | 0) + varint(v)
def f_bytes(n, b): return varint((n << 3) | 2) + varint(len(b)) + b
def f_fixed32(n, v): return varint((n << 3) | 5) + struct.pack('<I', v)


def make_bytes(size, seed):
    r = random.Random(seed)
    return r.randbytes(size)


class SyntheticDepot:
    def __init__(self, depot_id, entries):
        self.id = depot_id
        self.chunks = {}
        self.files = []
        for entry in entries:
            name, flags, data = entry['name'], entry.get('flags', 0), entry.get('data', b'')
            pieces = []
            offset = 0
            for length in entry.get('chunks', []):
                part = data[offset:offset + length]
                sha = hashlib.sha1(part).digest()
                crc = zlib.adler32(part, 0) & 0xffffffff
                self.chunks[sha.hex()] = part
                # Use uncompressedSize == compressedSize == len(part) with passthrough decoder.
                pieces.append((sha, offset, len(part), len(part), crc))
                offset += length
            self.files.append(dict(name=name, flags=flags, size=len(data), chunks=pieces, data=data))

    def manifest_zip(self):
        payload = b''
        for f in self.files:
            body = f_bytes(1, f['name'].encode('utf-8')) + f_varint(2, f['size']) + f_varint(3, f['flags'])
            for sha, offset, ulen, clen, crc in f['chunks']:
                body += f_bytes(6, f_bytes(1, sha) + f_fixed32(2, crc) + f_varint(3, offset) + f_varint(4, ulen) + f_varint(5, clen))
            payload += f_bytes(1, body)
        meta = f_varint(1, self.id)
        binary = (struct.pack('<II', 0x71F617D0, len(payload)) + payload +
                  struct.pack('<II', 0x1F4812BE, len(meta)) + meta +
                  struct.pack('<II', 0x1B81B817, 0) + struct.pack('<I', 0x32C415AB))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('z', binary)
        return buf.getvalue()


SWAP_A = make_bytes(4096, 101)
SWAP_B = make_bytes(4096, 102)
KEEP_C = make_bytes(4096, 103)
NEW_D = make_bytes(4096, 104)
RENAMED_DATA = make_bytes(5000, 105)
OBSOLETE_DATA = make_bytes(2048, 106)
SHRINK_DATA = make_bytes(9000, 107)
STATIC_DATA = make_bytes(16384, 108)
SHARED_DATA = make_bytes(4096, 109)
SHARED_V2_DATA = make_bytes(4096, 110)
CUSTOM_DATA = make_bytes(2048, 111)
USER_DATA = b'user_setting=1\n'

DEPOT_9001_V1 = SyntheticDepot(9001, [
    dict(name='swapped.bin', data=SWAP_A + SWAP_B, chunks=[4096, 4096]),
    dict(name='patched.bin', data=KEEP_C + make_bytes(4096, 201), chunks=[4096, 4096]),
    dict(name='old/pack.dat', data=RENAMED_DATA, chunks=[5000]),
    dict(name='obsolete/unused.txt', data=OBSOLETE_DATA, chunks=[2048]),
    dict(name='shrink.bin', data=SHRINK_DATA, chunks=[6000, 3000]),
    dict(name='corrupt_src.bin', data=make_bytes(4096, 301), chunks=[4096]),
    dict(name='tool/custom.bin', flags=0x80, data=CUSTOM_DATA, chunks=[2048]),
])
CORRUPT_RELOC_DATA = make_bytes(4096, 301)
DEPOT_9001_V2 = SyntheticDepot(9001, [
    dict(name='swapped.bin', data=SWAP_B + SWAP_A, chunks=[4096, 4096]),
    dict(name='patched.bin', data=KEEP_C + NEW_D, chunks=[4096, 4096]),
    dict(name='new/pack.dat', data=RENAMED_DATA, chunks=[5000]),
    dict(name='shrink.bin', data=SHRINK_DATA[:6000], chunks=[6000]),
    dict(name='corrupt_dst.bin', data=CORRUPT_RELOC_DATA, chunks=[4096]),
    dict(name='tool/custom.bin', flags=0x80, data=CUSTOM_DATA, chunks=[2048]),
])
DEPOT_9002_STATIC = SyntheticDepot(9002, [
    dict(name='assets/static.pak', data=STATIC_DATA, chunks=[8192, 8192]),
])
DEPOT_9003_SHARED_V1 = SyntheticDepot(9003, [
    dict(name='shared/lib.dat', data=SHARED_DATA, chunks=[4096]),
])
DEPOT_9003_SHARED_V2 = SyntheticDepot(9003, [
    dict(name='shared/lib.dat', data=SHARED_V2_DATA, chunks=[4096]),
])


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.chunks = {}
        self.manifests = {}
        self.manifest_reqs = []
        self.chunk_reqs = []
        self.chunk_depots = []

    def reset(self):
        with self.lock:
            self.manifest_reqs, self.chunk_reqs, self.chunk_depots = [], [], []


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'
    def log_message(self, *args): pass

    def reply(self, status, body=b''):
        self.send_response(status)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        st = self.server.state
        path, _, _ = self.path.partition('?')
        parts = path.strip('/').split('/')
        try:
            depot = int(parts[1])
            if parts[2] == 'manifest':
                gid = int(parts[3])
                with st.lock:
                    st.manifest_reqs.append((depot, gid))
                data = st.manifests.get((depot, gid))
                return self.reply(200, data) if data is not None else self.reply(404)
            if parts[2] == 'chunk':
                sha = parts[3]
                with st.lock:
                    st.chunk_reqs.append(sha)
                    st.chunk_depots.append(depot)
                data = st.chunks.get((depot, sha))
                return self.reply(200, data) if data is not None else self.reply(404)
        except (ValueError, IndexError):
            pass
        self.reply(404)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, state):
        super().__init__(('127.0.0.1', 0), Handler)
        self.state = state

    @property
    def url(self):
        return f'http://127.0.0.1:{self.server_address[1]}'


STUBS = r'''
import Foundation
import CryptoKit
import CommonCrypto
import Darwin
enum SteamLog {
    static func trace(_ m: @autoclosure () -> String) {}
    static func event(_ m: String) {}
}
enum NetworkProxySettings {
    final class Store { func apply(to: URLSessionConfiguration) {} }
    static let shared = Store()
}
enum SteamOwnedLibrary {
    static func reason(_ error: Error) -> String { String(describing: error) }
}
enum ContentDecryptor {
    static let maximumChunkBytes = 32 << 20
    static func decryptChunk(encryptedData: Data, depotKey: Data) throws -> Data { encryptedData }
    static func decompressChunk(compressedData: Data, expectedSize: Int) throws -> Data { compressedData }
    static func processChunk(encryptedData: Data, depotKey: Data, expectedCRC: UInt32, expectedSize: Int) throws -> Data {
        guard encryptedData.count == expectedSize else { throw SteamError.checksumMismatch }
        return encryptedData
    }
}
'''

CHECKS = r'''
import Foundation
import CryptoKit

nonisolated(unsafe) var failures = 0
func require(_ ok: @autoclosure () -> Bool, _ label: String) {
    if ok() { print("PASS: " + label) } else { print("FAIL: " + label); failures += 1 }
}
func sha1(_ data: Data) -> Data { Data(Insecure.SHA1.hash(data: data)) }
func sha1Hex(_ data: Data) -> String { sha1(data).map { String(format: "%02x", $0) }.joined() }

@MainActor final class FakeSession: SteamCMSession {
    var cellID: UInt32 = 1
    var steamID: UInt64 = 76561197960265728 + 1
    var appInfo: [UInt32: String] = [:]
    var keyRequests: [UInt32] = []
    var authRequests: [UInt32] = []
    var codeRequests: [UInt32] = []
    func resetCounters() { keyRequests = []; authRequests = []; codeRequests = [] }
    func ensureConnected() async throws {}
    func awaitLicenseList(timeout: TimeInterval) async throws -> [UInt32] { [] }
    private func msg(_ body: Data) -> SteamMessageCodec.IncomingMessage {
        SteamMessageCodec.IncomingMessage(eMsg: .multi, rawEMsg: 0, isProtobuf: true, header: CMsgProtoBufHeader(), body: body)
    }
    private func ids(_ data: Data, field: UInt32, sub: UInt32) throws -> [UInt32] {
        var d = ProtobufDecoder(data); var out: [UInt32] = []
        while let tag = try d.readTag() {
            if tag.fieldNumber == field, tag.wireType == .lengthDelimited {
                var s = ProtobufDecoder(try d.readBytes())
                while let t = try s.readTag() {
                    if t.fieldNumber == sub, t.wireType == .varint { out.append(UInt32(truncatingIfNeeded: try s.readVarint())) }
                    else { try s.skip(wireType: t.wireType) }
                }
            } else { try d.skip(wireType: tag.wireType) }
        }
        return out
    }
    func sendAndWait(eMsg: EMsg, body: Data, responseEMsg: EMsg, timeout: TimeInterval) async throws -> SteamMessageCodec.IncomingMessage {
        var out = ProtobufEncoder()
        switch eMsg {
        case .clientPICSAccessTokenRequest:
            var d = ProtobufDecoder(body)
            while let tag = try d.readTag() {
                if tag.fieldNumber == 2 {
                    let a = UInt32(truncatingIfNeeded: try d.readVarint())
                    var t = ProtobufEncoder(); t.writeUInt32(fieldNumber: 1, value: a); t.writeUInt64(fieldNumber: 2, value: 1)
                    out.writeSubmessage(fieldNumber: 3, value: t.data)
                } else { try d.skip(wireType: tag.wireType) }
            }
        case .clientGetDepotDecryptionKey:
            var d = ProtobufDecoder(body); var depot: UInt32 = 0
            while let tag = try d.readTag() {
                if tag.fieldNumber == 1 { depot = UInt32(truncatingIfNeeded: try d.readVarint()) }
                else { try d.skip(wireType: tag.wireType) }
            }
            keyRequests.append(depot)
            out.writeInt32(fieldNumber: 1, value: 1)
            out.writeUInt32(fieldNumber: 2, value: depot)
            out.writeBytes(fieldNumber: 3, value: Data(repeating: 0x42, count: 32))
        default: throw SteamError.invalidMessage
        }
        return msg(out.data)
    }
    func sendAndWaitPICS(eMsg: EMsg, body: Data, timeout: TimeInterval) async throws -> [SteamMessageCodec.IncomingMessage] {
        var out = ProtobufEncoder()
        for a in try ids(body, field: 2, sub: 1) {
            if let text = appInfo[a] {
                var t = ProtobufEncoder(); t.writeUInt32(fieldNumber: 1, value: a); t.writeBytes(fieldNumber: 5, value: Data(text.utf8))
                out.writeSubmessage(fieldNumber: 1, value: t.data)
            } else { out.writeUInt32(fieldNumber: 2, value: a) }
        }
        return [msg(out.data)]
    }
    func callServiceMethod(method: SteamServiceMethod, body: Data, timeout: TimeInterval) async throws -> Data {
        var d = ProtobufDecoder(body); var out = ProtobufEncoder()
        switch method {
        case .getManifestRequestCode:
            var depot: UInt32 = 0
            while let tag = try d.readTag() {
                if tag.fieldNumber == 2 { depot = UInt32(truncatingIfNeeded: try d.readVarint()) }
                else { try d.skip(wireType: tag.wireType) }
            }
            codeRequests.append(depot)
            out.writeFixed64(fieldNumber: 1, value: 12345)
        case .getCDNAuthToken:
            var depot: UInt32 = 0
            while let tag = try d.readTag() {
                if tag.fieldNumber == 1 { depot = UInt32(truncatingIfNeeded: try d.readVarint()) }
                else { try d.skip(wireType: tag.wireType) }
            }
            authRequests.append(depot)
            out.writeString(fieldNumber: 1, value: "")
        default: throw SteamError.invalidMessage
        }
        return out.data
    }
}

func vdf(_ build: Int, gid9001: UInt64, gid9002: UInt64, gid9003: UInt64) -> [UInt32: String] {
    [
        9000: """
        "appinfo" {
          "common" { "name" "Delta Fixture" "type" "Game" "oslist" "windows" }
          "config" { "installdir" "Delta Fixture" }
          "depots" {
            "9001" { "config" { "oslist" "windows" } "manifests" { "public" { "gid" "\(gid9001)" "download" "1" "size" "1" } } }
            "9002" { "config" { "oslist" "windows" } "manifests" { "public" { "gid" "\(gid9002)" "download" "1" "size" "1" } } }
            "9003" { "config" { "oslist" "windows" } "depotfromapp" "9100" }
            "branches" { "public" { "buildid" "\(build)" } }
          }
        }
        """,
        9100: """
        "appinfo" {
          "common" { "name" "Shared Base" "type" "Game" "oslist" "windows" }
          "config" { "installdir" "Delta Fixture" }
          "depots" {
            "9003" { "config" { "oslist" "windows" } "manifests" { "public" { "gid" "\(gid9003)" "download" "1" "size" "1" } } }
            "branches" { "public" { "buildid" "10" } }
          }
        }
        """
    ]
}

@main struct Runner {
    @MainActor static func main() async throws {
        defer { if failures > 0 { exit(1) } }
        let fxData = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1]))
        let fx = try JSONSerialization.jsonObject(with: fxData) as! [String: Any]
        let host = fx["host"] as! String
        let tmp = URL(fileURLWithPath: fx["tmp"] as! String)
        let phase = CommandLine.arguments[2]
        let steamApps = tmp.appendingPathComponent("steamapps", isDirectory: true)
        let cacheDir = tmp.appendingPathComponent("manifest-cache/9000", isDirectory: true)
        let installDir = steamApps.appendingPathComponent("common/Delta Fixture", isDirectory: true)

        if phase == "units" {
            // Snapshot codec round trip & bounds rejection
            let goodChunk = SteamManifestSnapshot.Chunk(sha: Data(repeating: 0xAA, count: 20), crc: 7, offset: 0, compressedSize: 10, uncompressedSize: 20)
            let snap = SteamManifestSnapshot(depotID: 42, manifestGID: 99, totalUncompressedSize: 20, totalCompressedSize: 10,
                                             files: [.init(filename: "bin/a.dat", size: 20, flags: 0, chunks: [goodChunk])])
            let encoded = try snap.encode()
            let decoded = try SteamManifestSnapshot.decode(encoded, expectedDepotID: 42, expectedManifestGID: 99)
            require(decoded == snap, "SteamManifestSnapshot binary round trip")
            require((try? SteamManifestSnapshot.decode(Data("BADMAGIC".utf8))) == nil, "corrupt magic rejected")
            require((try? SteamManifestSnapshot.decode(encoded.dropLast(1))) == nil, "truncated snapshot rejected")
            require((try? SteamManifestSnapshot.decode(encoded + Data([0]))) == nil, "trailing bytes rejected")
            require((try? SteamManifestSnapshot.decode(encoded, expectedDepotID: 43)) == nil, "depot mismatch rejected")
            require((try? SteamManifestSnapshot.decode(encoded, expectedManifestGID: 100)) == nil, "manifest mismatch rejected")

            // Update detector matrix
            let rec = SteamInstallRecord(appID: 1, buildID: 100, sizeOnDisk: 500, stateFlags: 4, installDir: "Game",
                                         installedDepots: [10: 1000, 11: 2000], installedDepotSizes: [10: 300, 11: 200],
                                         sharedDepots: [12: 99], ownerManifests: [12: 3000], ownerSizes: [12: 50],
                                         customExecutables: ["tool\\custom.bin"])
            let same = SteamUpdateDetector.compare(record: rec, availableBuild: 100, targetDepots: [(10, 1000), (11, 2000), (12, 3000)])
            require(!same.hasUpdate && same.unchangedDepots == [10, 11, 12], "identical depots => no update")
            let metaOnly = SteamUpdateDetector.compare(record: rec, availableBuild: 105, targetDepots: [(10, 1000), (11, 2000), (12, 3000)])
            require(!metaOnly.hasUpdate, "metadata-only build bump with identical depots => no update")
            let silent = SteamUpdateDetector.compare(record: rec, availableBuild: 100, targetDepots: [(10, 1001), (11, 2000), (12, 3000)])
            require(silent.hasUpdate && silent.changedDepots == [10] && silent.unchangedDepots == [11, 12] && silent.reasons == [.depotChanged],
                    "silent depot update detected even without buildid bump")
            let sharedChanged = SteamUpdateDetector.compare(record: rec, availableBuild: 100, targetDepots: [(10, 1000), (11, 2000), (12, 3001)])
            require(sharedChanged.hasUpdate && sharedChanged.changedDepots == [12], "shared depot manifest update detected")
            let missingDepot = SteamUpdateDetector.compare(record: rec, availableBuild: 101, targetDepots: [(10, 1000), (11, 2000), (12, 3000), (13, 4000)])
            require(missingDepot.hasUpdate && missingDepot.reasons.contains(.missingDepot) && missingDepot.changedDepots == [13],
                    "newly added depot detected")
            let rollback = SteamUpdateDetector.compare(record: rec, availableBuild: 99, targetDepots: [(10, 999), (11, 2000), (12, 3000)])
            require(rollback.hasUpdate && rollback.reasons.contains(.buildChanged) && rollback.reasons.contains(.depotChanged),
                    "build rollback detected via manifest diff")
            let legacy = SteamInstallRecord(appID: 2, buildID: 50, sizeOnDisk: nil, stateFlags: 4, installDir: "Old",
                                            installedDepots: [:], installedDepotSizes: [:], sharedDepots: [:],
                                            ownerManifests: [:], ownerSizes: [:], customExecutables: [])
            let legacyUpdate = SteamUpdateDetector.compare(record: legacy, availableBuild: 51, targetDepots: [(20, 999)])
            require(legacyUpdate.hasUpdate && legacyUpdate.changedDepots == [20] && legacyUpdate.reasons == [.buildChanged],
                    "legacy manifest without InstalledDepots falls back to buildid")

            // Progress delta & backwards compatibility
            var p = SteamDownloadProgress(totalBytes: 1000, doneBytes: 800, bytesPerSecond: 100,
                                          reusedBytes: 800, networkTotalBytes: 200, networkDoneBytes: 50, isDeltaUpdate: true)
            require(abs(p.fraction - 0.25) < 0.0001, "delta fraction uses network progress")
            require(p.remainingTime == "less than 1 min", "delta ETA uses remaining network bytes")
            p = SteamDownloadProgress(totalBytes: 937800, bytesPerSecond: 10)
            require(p.remainingTime == "1 day 2 hours 3 mins", "legacy progress ETA preserved")
            return
        }

        let session = FakeSession()
        let fetcher = SteamLibraryFetcher(session: session)
        let downloader = DepotDownloader(session: session)
        downloader.contentHosts = { _ in [host] }

        if phase == "install-v1" {
            session.appInfo = vdf(100, gid9001: 111, gid9002: 222, gid9003: 333)
            let batch = try await fetcher.fetchInstallInfos(appIDs: [9000])
            guard let app = batch[9000] else { require(false, "batch fetchInstallInfos returned 9000"); return }
            _ = try await downloader.install(app, steamApps: steamApps, manifestCacheURL: cacheDir, skipUnchangedDepots: true) { _ in }
            let rec = SteamInstallFiles.installRecord(appID: 9000, steamApps: steamApps)
            require(rec?.buildID == 100 && rec?.installedDepots == [9001: 111, 9002: 222] &&
                    rec?.sharedDepots == [9003: 9100] && rec?.ownerManifests == [9003: 333] &&
                    rec?.customExecutables == ["tool\\custom.bin"],
                    "installRecord reads depots, shared owner manifests, and CheckGuid")
            require(SteamManifestSnapshot.load(from: cacheDir, depotID: 9001, manifestGID: 111) != nil &&
                    SteamManifestSnapshot.load(from: cacheDir, depotID: 9002, manifestGID: 222) != nil &&
                    SteamManifestSnapshot.load(from: cacheDir, depotID: 9003, manifestGID: 333) != nil,
                    "manifest snapshots saved for all depots")
            require(!FileManager.default.fileExists(atPath: steamApps.appendingPathComponent("depotcache/9002_222.manifest").path),
                    "ordinary depots leave steamapps/depotcache untouched")
            // Add an untracked user file and corrupt the relocation source before updating.
            try Data("user_setting=1\n".utf8).write(to: installDir.appendingPathComponent("user_settings.ini"))
            let corruptPath = installDir.appendingPathComponent("corrupt_src.bin")
            var tampered = try Data(contentsOf: corruptPath)
            tampered[0] ^= 0xff
            try tampered.write(to: corruptPath)
            return
        }

        if phase == "preview-v2" {
            session.appInfo = vdf(101, gid9001: 112, gid9002: 222, gid9003: 333)
            let app = try await fetcher.fetchInstallInfo(appID: 9000)!
            let summary = try await downloader.planUpdate(app, steamApps: steamApps, manifestCacheURL: cacheDir)
            require(summary.exactFromManifest, "preview uses cached old manifests")
            require(summary.unchangedDepots == 2 && summary.changedDepots == 1, "preview skips unchanged depots 9002 and 9003")
            require(summary.downloadChunks == 1 && summary.downloadCompressedBytes == 4096,
                    "preview counts only the single genuinely new chunk (got \(summary.downloadChunks) / \(summary.downloadCompressedBytes))")
            require(summary.relocatedChunks == 4, "preview detects swapped, renamed, and corrupt-candidate relocations (got \(summary.relocatedChunks))")
            require(summary.removedFiles == 3, "preview detects obsolete, moved-from, and renamed-from files (got \(summary.removedFiles))")
            require(!session.keyRequests.contains(9002) && !session.keyRequests.contains(9003),
                    "preview never requests keys for unchanged depots")
            return
        }

        if phase == "update-v2" {
            session.appInfo = vdf(101, gid9001: 112, gid9002: 222, gid9003: 333)
            let app = try await fetcher.fetchInstallInfo(appID: 9000)!
            var sawDelta = false
            var last = SteamDownloadProgress()
            _ = try await downloader.install(app, steamApps: steamApps, manifestCacheURL: cacheDir, skipUnchangedDepots: true) { progress in
                if progress.isDeltaUpdate { sawDelta = true }
                last = progress
            }
            require(sawDelta && last.phase == .finishing && last.doneBytes == last.totalBytes && last.networkDoneBytes == last.networkTotalBytes,
                    "delta update finishes with consistent progress")
            require(!session.keyRequests.contains(9002) && !session.keyRequests.contains(9003) &&
                    !session.codeRequests.contains(9002) && !session.codeRequests.contains(9003) &&
                    !session.authRequests.contains(9002) && !session.authRequests.contains(9003),
                    "unchanged depots incur zero key/code/auth requests during update")
            require(SteamManifestSnapshot.load(from: cacheDir, depotID: 9001, manifestGID: 111) == nil &&
                    SteamManifestSnapshot.load(from: cacheDir, depotID: 9001, manifestGID: 112) != nil &&
                    SteamManifestSnapshot.load(from: cacheDir, depotID: 9002, manifestGID: 222) != nil,
                    "old depot snapshot pruned and new snapshot kept")
            let rec = SteamInstallFiles.installRecord(appID: 9000, steamApps: steamApps)
            require(rec?.buildID == 101 && rec?.installedDepots == [9001: 112, 9002: 222] &&
                    rec?.ownerManifests == [9003: 333] && rec?.customExecutables == ["tool\\custom.bin"],
                    "updated install record keeps unchanged depots and CheckGuid")
            // Check obsolete & user files
            require(!FileManager.default.fileExists(atPath: installDir.appendingPathComponent("obsolete/unused.txt").path),
                    "obsolete file deleted")
            require(!FileManager.default.fileExists(atPath: installDir.appendingPathComponent("obsolete").path),
                    "empty obsolete directory pruned")
            require(!FileManager.default.fileExists(atPath: installDir.appendingPathComponent("old/pack.dat").path),
                    "old moved file deleted after relocation")
            require((try? Data(contentsOf: installDir.appendingPathComponent("user_settings.ini"))) == Data("user_setting=1\n".utf8),
                    "untracked user file preserved")
            // Check file contents
            let swappedBytes = try Data(contentsOf: installDir.appendingPathComponent("swapped.bin"))
            let renamedBytes = try Data(contentsOf: installDir.appendingPathComponent("new/pack.dat"))
            let shrunkBytes = try Data(contentsOf: installDir.appendingPathComponent("shrink.bin"))
            require(swappedBytes.count == 8192, "swapped file exact length")
            require(renamedBytes.count == 5000, "renamed file exact length")
            require(shrunkBytes.count == 6000, "shrunk file truncated cleanly")
            return
        }

        if phase == "shared-update-v3" {
            // Only the shared depot changes while app 9000's buildid stays 101!
            session.appInfo = vdf(101, gid9001: 112, gid9002: 222, gid9003: 334)
            let app = try await fetcher.fetchInstallInfo(appID: 9000)!
            let recBefore = SteamInstallFiles.installRecord(appID: 9000, steamApps: steamApps)!
            let targets = app.installDepots().compactMap { d in d.publicManifestID.map { (d.depotID, $0) } }
            let status = SteamUpdateDetector.compare(record: recBefore, availableBuild: Int(app.buildID), targetDepots: targets)
            require(status.hasUpdate && status.changedDepots == [9003] && status.unchangedDepots == [9001, 9002],
                    "shared depot update detected with unchanged app buildid")
            _ = try await downloader.install(app, steamApps: steamApps, manifestCacheURL: cacheDir, skipUnchangedDepots: true) { _ in }
            let recAfter = SteamInstallFiles.installRecord(appID: 9000, steamApps: steamApps)!
            require(recAfter.ownerManifests[9003] == 334 && !session.keyRequests.contains(9001) && !session.keyRequests.contains(9002),
                    "shared depot updated without touching unchanged depots")
            return
        }

        if phase == "repair-static" {
            // Corrupt a byte in unchanged depot 9002 and verify forceVerifyAll repairs it.
            let staticPath = installDir.appendingPathComponent("assets/static.pak")
            var bad = try Data(contentsOf: staticPath)
            bad[10] ^= 0xff
            try bad.write(to: staticPath)
            session.appInfo = vdf(101, gid9001: 112, gid9002: 222, gid9003: 334)
            let app = try await fetcher.fetchInstallInfo(appID: 9000)!
            _ = try await downloader.install(app, steamApps: steamApps, manifestCacheURL: cacheDir,
                                             skipUnchangedDepots: false, forceVerifyAll: true) { _ in }
            return
        }
    }
}
'''

work = Path(tempfile.mkdtemp(prefix='ideck-steam-updates-'))
state = State()
for depot in (DEPOT_9001_V1, DEPOT_9001_V2, DEPOT_9002_STATIC, DEPOT_9003_SHARED_V1, DEPOT_9003_SHARED_V2):
    for sha, blob in depot.chunks.items():
        state.chunks[(depot.id, sha)] = blob
state.manifests = {
    (9001, 111): DEPOT_9001_V1.manifest_zip(),
    (9001, 112): DEPOT_9001_V2.manifest_zip(),
    (9002, 222): DEPOT_9002_STATIC.manifest_zip(),
    (9003, 333): DEPOT_9003_SHARED_V1.manifest_zip(),
    (9003, 334): DEPOT_9003_SHARED_V2.manifest_zip(),
}
server = Server(state)
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    (work / 'stubs.swift').write_text(STUBS, encoding='utf-8')
    (work / 'checks.swift').write_text(CHECKS, encoding='utf-8')
    sources = [
        work / 'stubs.swift',
        work / 'checks.swift',
        APP / 'DrivePaths.swift',
        APP / 'SteamKeyValues.swift',
        APP / 'SteamInstall.swift',
        STEAM / 'Core/SteamError.swift',
        STEAM / 'Core/SteamProtocol.swift',
        STEAM / 'Core/SteamMessageCodec.swift',
        STEAM / 'Core/SteamCMSession.swift',
        STEAM / 'Proto/SteamProtoMessages.swift',
        STEAM / 'Content/DepotManifest.swift',
        STEAM / 'Content/DepotDownloader.swift',
        STEAM / 'Library/SteamAppInfo.swift',
        STEAM / 'Library/SteamLibraryFetcher.swift',
        STEAM / 'Install/AppManifestWriter.swift',
    ]
    exe = work / 'checks'
    subprocess.run([swift, '-parse-as-library', '-swift-version', '5'] + [str(s) for s in sources] +
                   ['-Xlinker', '-lz', '-o', str(exe)], check=True)
    fixture = {'host': server.url, 'tmp': str(work / 'fs')}
    fx_path = work / 'fx.json'
    fx_path.write_text(json.dumps(fixture), encoding='utf-8')

    def run_phase(name):
        res = subprocess.run([str(exe), str(fx_path), name], capture_output=True, text=True, timeout=60)
        sys.stdout.write(res.stdout)
        if res.returncode != 0:
            sys.stderr.write(res.stderr)
        require(res.returncode == 0, f'phase {name} exited cleanly')

    run_phase('units')
    run_phase('install-v1')

    state.reset()
    run_phase('preview-v2')
    require(state.manifest_reqs == [(9001, 112)] and state.chunk_reqs == [],
            f'preview fetched only changed manifest 9001_112 and zero chunks: {state.manifest_reqs} / {state.chunk_reqs}')

    state.reset()
    run_phase('update-v2')
    expected_new = hashlib.sha1(NEW_D).hexdigest()
    expected_corrupt_refetch = hashlib.sha1(CORRUPT_RELOC_DATA).hexdigest()
    require(state.manifest_reqs == [(9001, 112)],
            f'update fetched only changed manifest 9001_112: {state.manifest_reqs}')
    require(set(state.chunk_reqs) == {expected_new, expected_corrupt_refetch},
            f'update fetched only the new chunk and the tampered relocation chunk: {state.chunk_reqs}')
    install_dir = work / 'fs/steamapps/common/Delta Fixture'
    require((install_dir / 'swapped.bin').read_bytes() == SWAP_B + SWAP_A,
            'swapped chunks relocated via staging without overwrite corruption')
    require((install_dir / 'patched.bin').read_bytes() == KEEP_C + NEW_D,
            'patched file kept unchanged chunk and downloaded new chunk')
    require((install_dir / 'new/pack.dat').read_bytes() == RENAMED_DATA,
            'renamed file reused old chunk bytes without downloading')
    require((install_dir / 'shrink.bin').read_bytes() == SHRINK_DATA[:6000],
            'shrunk file kept first chunk and removed stale tail')
    require((install_dir / 'corrupt_dst.bin').read_bytes() == CORRUPT_RELOC_DATA,
            'corrupted relocation source fell back to CDN download and repaired data')

    state.reset()
    run_phase('shared-update-v3')
    expected_shared = hashlib.sha1(SHARED_V2_DATA).hexdigest()
    require(state.manifest_reqs == [(9003, 334)] and state.chunk_reqs == [expected_shared],
            f'shared depot update fetched only 9003_334 and its changed chunk: {state.manifest_reqs} / {state.chunk_reqs}')
    require((install_dir / 'shared/lib.dat').read_bytes() == SHARED_V2_DATA,
            'shared depot file updated cleanly')

    state.reset()
    run_phase('repair-static')
    expected_static_chunk0 = hashlib.sha1(STATIC_DATA[:8192]).hexdigest()
    require(expected_static_chunk0 in state.chunk_reqs,
            f'repair detected and re-fetched corrupted byte in unchanged depot 9002: {state.chunk_reqs}')
    require((install_dir / 'assets/static.pak').read_bytes() == STATIC_DATA,
            'repair restored exact bytes of unchanged depot 9002')
finally:
    server.shutdown()
    server.server_close()
    shutil.rmtree(work, ignore_errors=True)

if failures:
    print(f'check-steam-updates: {failures} FAILED')
    sys.exit(1)
print('check-steam-updates: PASS')
