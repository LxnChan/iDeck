#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Exercise overlapping production artwork session acquisitions with counted pools."""
import argparse
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
parser = argparse.ArgumentParser()
parser.add_argument('--require-swift', action='store_true')
args = parser.parse_args()
swift = shutil.which('swiftc')
if not swift:
    if args.require_swift:
        raise SystemExit('swiftc is required for artwork pool checks')
    print('SKIP: artwork pool execution requires macOS swiftc (required in CI)')
    raise SystemExit(0)

source = (ROOT / 'app/Madeira/SteamGames.swift').read_text(encoding='utf-8')


def block(marker):
    start = source.index(marker)
    opening = source.index('{', start)
    depth = 1
    for end in range(opening + 1, len(source)):
        depth += (source[end] == '{') - (source[end] == '}')
        if depth == 0:
            return source[start:end + 1]
    raise AssertionError(marker)


driver = r'''
import Foundation

final class CountedSession: @unchecked Sendable {
    static var created = 0, closed = 0
    let configuration: URLSessionConfiguration
    private var finished = false
    init(configuration: URLSessionConfiguration) {
        self.configuration = configuration
        Self.created += 1
    }
    func finishTasksAndInvalidate() {
        precondition(!finished, "a pool must close exactly once")
        finished = true
        Self.closed += 1
    }
}

@MainActor final class NetworkProxySettings {
    static let shared = NetworkProxySettings()
    var isAppActive = true, type = "HTTP", cleanHost = "127.0.0.1", port = 7890
    func apply(to config: URLSessionConfiguration) {
        config.connectionProxyDictionary = isAppActive ? ["HTTPPort": port] : nil
    }
    func makeSession(configuration: URLSessionConfiguration) -> CountedSession {
        apply(to: configuration)
        return CountedSession(configuration: configuration)
    }
}

actor ArtworkPool {
    private var burstSession: CountedSession?
    private var burstProxyKey: String?
    private var activeFetches = 0
'''
for marker in ['private func acquireSession()', 'private func releaseSession()']:
    driver += block(marker).replace('URLSession', 'CountedSession') \
        .replace('CountedSessionConfiguration', 'URLSessionConfiguration') + '\n'

driver += r'''
    func burst(_ count: Int) async -> [CountedSession] {
        await withTaskGroup(of: CountedSession.self) { group in
            for _ in 0..<count {
                group.addTask { await self.acquireSession() }
            }
            var sessions: [CountedSession] = []
            for await session in group { sessions.append(session) }
            return sessions
        }
    }
    func finish(_ count: Int) {
        for _ in 0..<count { releaseSession() }
    }
}

func onePool(_ sessions: [CountedSession]) -> CountedSession {
    precondition(Set(sessions.map(ObjectIdentifier.init)).count == 1,
                 "overlapping artwork requests must share one pool")
    return sessions[0]
}

@main struct Checks {
    static func main() async {
        let pool = ArtworkPool()
        for _ in 0..<8 {
            let before = CountedSession.created
            let session = onePool(await pool.burst(64))
            precondition(CountedSession.created == before + 1)
            precondition(session.configuration.httpMaximumConnectionsPerHost == 6)
            precondition(session.configuration.timeoutIntervalForResource == 25)
            await pool.finish(63)
            precondition(CountedSession.closed == before, "keep the pool until its last fetch finishes")
            await pool.finish(1)
            precondition(CountedSession.closed == CountedSession.created)
        }
        let old = onePool(await pool.burst(32))
        await MainActor.run { NetworkProxySettings.shared.port = 9000 }
        let new = onePool(await pool.burst(32))
        precondition(old !== new)
        precondition(old.configuration.connectionProxyDictionary?["HTTPPort"] as? Int == 7890)
        precondition(new.configuration.connectionProxyDictionary?["HTTPPort"] as? Int == 9000)
        precondition(CountedSession.closed == CountedSession.created - 1)
        await pool.finish(64)
        precondition(CountedSession.closed == CountedSession.created)
        await MainActor.run { NetworkProxySettings.shared.isAppActive = false }
        let direct = onePool(await pool.burst(32))
        precondition(direct.configuration.connectionProxyDictionary == nil)
        await pool.finish(32)
        precondition(CountedSession.closed == CountedSession.created)
        print("PASS: overlapping artwork requests share one pool; idle and replaced pools close; proxy snapshots stay consistent")
    }
}
'''

with tempfile.TemporaryDirectory(prefix='ideck-artwork-pool-') as directory:
    path = Path(directory)
    main = path / 'Checks.swift'
    main.write_text(driver, encoding='utf-8')
    subprocess.run([swift, '-parse-as-library', '-swift-version', '5', str(main),
                    '-o', str(path / 'checks')], check=True)
    subprocess.run([str(path / 'checks')], check=True, timeout=30)
