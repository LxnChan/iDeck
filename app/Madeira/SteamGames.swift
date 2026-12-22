// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright 2026 125hz
// Madeira Converter Exception: see LICENSE-EXCEPTION.md

import CoreImage
import ImageIO
import SwiftUI

// Steam games in the library (docs/LIBRARY.md, "Steam setup", and
// docs/STEAM_LIBRARY.md): the games Steam has installed in the prefix, which is
// Madeira Dock's own discovery (MadeiraDock.games: Steam's
// appmanifest_<appid>.acf records in the client's library and the other C:
// libraries its libraryfolders.vdf lists), and the account's owned games that
// are not installed yet (SteamOwnedLibrary), which can be installed here.
// Play starts an installed game through Madeira Dock's launch path
// (ContentView.startDock), so Valve's own client signs in, checks the licence
// and starts it. No program names are involved: a game is its App ID.
// Log tag: [steam-games] (App IDs and counts only).

// MARK: - Rules (Foundation only; tests/host/check-onboarding.py compiles this part)

enum SteamGamesRules {
    /// One game of the section: installed by Steam, owned by the account, or both.
    struct Item: Identifiable, Equatable {
        let id: Int
        var name: String
        var installed: DockGame?
        var owned: SteamOwnedGame?
    }

    /// What a game's card says about it.
    enum Status: Equatable {
        case notInstalled, partlyInstalled, installed, updateAvailable
        case queued, downloading(Int), paused, failed

        /// The card's state pill, or nil for an installed game: its card shows only
        /// the pills of any library game (32-bit or 64-bit, graphics API, install
        /// size), and a newer build adds "Update" to them.
        var badge: String? {
            switch self {
            case .notInstalled: return "Not installed"
            case .partlyInstalled: return "Not fully installed"
            case .installed: return nil
            case .updateAvailable: return "Update"
            case .queued: return "Waiting"
            case .downloading(let percent): return "Downloading \(percent)%"
            case .paused: return "Paused"
            case .failed: return "Download failed"
            }
        }

        /// Whether the card shows the installed game's library pills.
        var showsFormat: Bool { self == .installed || self == .updateAvailable }
    }

    /// A download's state, as far as the status needs it.
    enum Transfer: Equatable { case queued, active(percent: Int), paused, failed }

    static func status(installed: DockGame?, transfer: Transfer?, updateAvailable: Bool) -> Status {
        if let transfer {
            switch transfer {
            case .queued: return .queued
            case .active(let percent): return .downloading(max(0, min(100, percent)))
            case .paused: return .paused
            case .failed: return .failed
            }
        }
        guard let installed else { return .notInstalled }
        if !installed.installed { return .partlyInstalled }
        return updateAvailable ? .updateAvailable : .installed
    }

    /// The games of both lists by App ID, installed ones first (each group by
    /// name), filtered by the library's search text. A game Steam installed
    /// but the account does not list (or that is listed before the library
    /// loaded) keeps the name of its install record.
    static func items(installed: [DockGame], owned: [SteamOwnedGame], search: String) -> [Item] {
        var byID: [Int: Item] = [:]
        for game in owned { byID[game.id] = Item(id: game.id, name: game.name, installed: nil, owned: game) }
        for game in installed {
            if var item = byID[game.id] { item.installed = game; byID[game.id] = item }
            else { byID[game.id] = Item(id: game.id, name: game.name, installed: game, owned: nil) }
        }
        let text = search.trimmingCharacters(in: .whitespaces)
        let all = byID.values.filter { text.isEmpty || $0.name.localizedCaseInsensitiveContains(text) }
        return all.sorted {
            let a = $0.installed != nil, b = $1.installed != nil
            if a != b { return a }
            let order = $0.name.localizedStandardCompare($1.name)
            return order == .orderedSame ? $0.id < $1.id : order == .orderedAscending
        }
    }

    /// The Steam section's groups, as in the fork's sectioned library: games
    /// being downloaded that Steam has no install record for yet, the games
    /// Steam has installed (both listed under the section's title), and the
    /// account's other games (its "Not installed" group). Each keeps `items`'
    /// order.
    struct Groups: Equatable {
        var downloading: [Item] = []
        var installed: [Item] = []
        var notInstalled: [Item] = []
    }

    static func groups(_ items: [Item], downloading: Set<Int>) -> Groups {
        var groups = Groups()
        for item in items {
            if item.installed != nil { groups.installed.append(item) }
            else if downloading.contains(item.id) { groups.downloading.append(item) }
            else { groups.notInstalled.append(item) }
        }
        return groups
    }

    /// What a game's library entry records, for the library's Sort by menu:
    /// when Madeira last started it, its size, and its place in the library.
    struct Recorded: Equatable {
        var lastPlayed: Date?
        var bytes: Int64?
        var position: Int
    }

    /// Installed games in the library's Sort by order ("played", "name",
    /// "added" or "size"), compared as the library compares the games you
    /// added. A game without a library entry yet (never opened, or installed
    /// by Steam's client) sorts as never played, of unknown size and, for
    /// "added", after the games that have one; ties go by name.
    static func sorted(_ items: [Item], by sort: String, recorded: [Int: Recorded]) -> [Item] {
        func byName(_ a: Item, _ b: Item) -> Bool {
            let order = a.name.localizedStandardCompare(b.name)
            return order == .orderedSame ? a.id < b.id : order == .orderedAscending
        }
        return items.sorted { a, b in
            let ra = recorded[a.id], rb = recorded[b.id]
            switch sort {
            case "added":
                if ra?.position != rb?.position { return (ra?.position ?? -1) > (rb?.position ?? -1) }
            case "played":
                if ra?.lastPlayed != rb?.lastPlayed { return (ra?.lastPlayed ?? .distantPast) > (rb?.lastPlayed ?? .distantPast) }
            case "size":
                if ra?.bytes != rb?.bytes { return (ra?.bytes ?? -1) > (rb?.bytes ?? -1) }
            default:
                break
            }
            return byName(a, b)
        }
    }

    /// Whether the library shows the Steam section: Dock is available, and there is
    /// a game to show, a sign-in whose library is on its way, or (with the owned
    /// library on) a signed-out account the section invites to sign in.
    static func showsSection(dock: Bool, library: Bool = false, signedIn: Bool, count: Int) -> Bool {
        dock && (count > 0 || signedIn || library)
    }

    /// Whether the section shows its "Sign in to Steam" card instead of the account's games.
    static func showsSignIn(library: Bool, signedIn: Bool) -> Bool { library && !signedIn }

    /// Why Play is not offered yet, or nil when Dock can be asked to start the game.
    /// Valve's client still decides at launch.
    static func blocker(installed: Bool, client: Bool, signedIn: Bool, updating: Bool = false) -> String? {
        if !installed { return "Steam does not list this game as fully installed yet." }
        if updating { return "This game is being downloaded. Play is available when it is done." }
        if !client { return "Madeira Dock needs Valve's client components. Download them in Settings › Steam › Madeira Dock." }
        if !signedIn { return "Sign in to Steam in Settings › Steam to play." }
        return nil
    }

    /// Steam's public store artwork for an App ID (no account data).
    static func cover(_ appID: Int) -> URL? {
        guard appID > 0 else { return nil }
        return URL(string: "https://cdn.cloudflare.steamstatic.com/steam/apps/\(appID)/library_600x900.jpg")
    }

    static let assetBase = "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/"

    /// A store artwork file name is a relative path of plain characters.
    static func safeAssetName(_ name: String) -> Bool {
        !name.isEmpty && name.utf8.count <= 256 && !name.hasPrefix("/") && !name.contains("..") &&
            name.unicodeScalars.allSatisfy { $0.isASCII && (CharacterSet.alphanumerics.contains($0) || "._-/".unicodeScalars.contains($0)) }
    }

    /// Artwork candidates for an App ID, in order: the capsule named in the
    /// game's product info (newer apps publish it only under a hashed folder),
    /// the legacy path, the same for a demo's full game, then the header image.
    /// A card tries them one after another.
    static func artwork(appID: Int, owned: (Int) -> SteamOwnedGame?) -> [URL] {
        var urls: [URL] = []
        func add(_ url: URL?) { if let url, !urls.contains(url) { urls.append(url) } }
        func asset(_ id: Int, _ name: String?) -> URL? {
            guard let name, safeAssetName(name) else { return nil }
            return URL(string: assetBase + "\(id)/" + name)
        }
        func direct(_ id: Int) {
            add(asset(id, owned(id)?.libraryCapsule))
            add(cover(id))
        }
        direct(appID)
        if let parent = owned(appID)?.parentID, parent != appID { direct(parent) }
        add(asset(appID, owned(appID)?.headerImage))
        return urls
    }
}

/// "Start with: The game" on a Steam game's Game details page: the game's own
/// program runs in Wine without Steam, which suits games that do not need Steam
/// (DRM-free ones). Which program is Steam's own launch configuration for the app
/// (its product info's `config.launch`), never a list of program names; when that
/// names nothing that can run here, the user picks one of the install folder's
/// programs. Madeira Dock stays the default.
enum SteamDirectStart {
    /// LibraryEntry.steamStart for this start; nil there is Madeira Dock.
    static let mode = "game"

    /// What "The game" starts: the program, relative to the install folder and
    /// spelt as on disk, its arguments, and its working folder (nil: the program's
    /// own folder; "": the install folder).
    struct Choice: Equatable {
        var program: String
        var arguments: String
        var folder: String?
        var launchIndex: UInt32? = nil
    }

    /// Launch types Steam gives entries that are not the game itself.
    static let otherKinds: Set<String> = ["server", "editor", "vr", "othervr", "openvroverlay", "osvr", "manual"]

    /// A path from Steam's launch configuration in slash form (bin/game.exe), or nil
    /// for anything that could leave the install folder or is not a plain name: an
    /// absolute path, a drive, "..", a control or reserved character. "." parts go.
    static func relativePath(_ raw: String) -> String? {
        let text = raw.trimmingCharacters(in: .whitespaces).replacingOccurrences(of: "\\", with: "/")
        guard !text.hasPrefix("/"), text.utf8.count <= 512,
              !text.unicodeScalars.contains(where: { $0.value < 0x20 || "<>:\"|?*".unicodeScalars.contains($0) }) else { return nil }
        var parts: [Substring] = []
        for part in text.split(separator: "/") where part != "." {
            if part == ".." { return nil }
            parts.append(part)
        }
        return parts.joined(separator: "/")
    }

    /// `relative` found under `root` one name at a time, exactly or else without case
    /// (as Windows finds it): its spelling on disk, or nil when a name is missing, the
    /// last one is not of the kind asked for, or the result leaves `root`.
    static func onDisk(_ relative: String, in root: URL, directory: Bool) -> String? {
        let fm = FileManager.default
        var url = root
        var spelled: [String] = []
        for part in relative.split(separator: "/").map(String.init) {
            guard let names = try? fm.contentsOfDirectory(atPath: url.path),
                  let name = names.first(where: { $0 == part }) ?? names.first(where: { $0.caseInsensitiveCompare(part) == .orderedSame })
            else { return nil }
            url.appendPathComponent(name)
            spelled.append(name)
        }
        var isDirectory: ObjCBool = false
        guard fm.fileExists(atPath: url.path, isDirectory: &isDirectory), isDirectory.boolValue == directory else { return nil }
        let base = root.resolvingSymlinksInPath().path
        let target = url.resolvingSymlinksInPath().path
        guard target == base ? directory : target.hasPrefix(base + "/") else { return nil }
        return spelled.joined(separator: "/")
    }

    /// The launch entry "The game" starts. Candidates are the Windows entries (no
    /// platform list, or one naming Windows) outside beta branches and of a kind that is
    /// the game itself; Steam's default comes first ("default", then no type or "none",
    /// then the other options), each in Steam's order with a 64-bit entry before one
    /// for any architecture before a 32-bit one. The first candidate whose program is a
    /// Windows program (.exe) inside the install folder, and whose working folder (when
    /// it names one) exists there, is taken.
    static func choose(_ options: [SteamLaunchOption], installFolder root: URL) -> Choice? {
        func rank(_ option: SteamLaunchOption) -> Int? {
            let type = option.type.lowercased()
            guard option.betaKey.isEmpty, !otherKinds.contains(type),
                  option.requiredDLC == nil || option.requiredDLC == "" || option.requiredDLC == "0",
                  option.oslist.isEmpty || option.oslist.lowercased().contains("windows") else { return nil }
            let kind: Int
            if type == "default" { kind = 0 } else if type.isEmpty || type == "none" { kind = 1 } else { kind = 2 }
            let arch: Int
            if option.osarch == "64" { arch = 0 } else if option.osarch.isEmpty { arch = 1 } else { arch = 2 }
            return kind * 3 + arch
        }
        var ranked: [(rank: Int, index: Int, option: SteamLaunchOption)] = []
        for (index, option) in options.enumerated() {
            if let value = rank(option) { ranked.append((rank: value, index: index, option: option)) }
        }
        ranked.sort { a, b in a.rank != b.rank ? a.rank < b.rank : a.index < b.index }
        let spaces = CharacterSet.whitespaces
        for entry in ranked {
            let option = entry.option
            guard let path = relativePath(option.executable), !path.isEmpty,
                  URL(fileURLWithPath: path).pathExtension.lowercased() == "exe",
                  let program = onDisk(path, in: root, directory: false) else { continue }
            var folder: String? = nil
            if !option.workingDir.trimmingCharacters(in: spaces).isEmpty {
                guard let relative = relativePath(option.workingDir) else { continue }
                if relative.isEmpty {
                    folder = ""
                } else {
                    guard let found = onDisk(relative, in: root, directory: true) else { continue }
                    folder = found
                }
            }
            return Choice(program: program, arguments: option.arguments.trimmingCharacters(in: spaces), folder: folder,
                          launchIndex: option.index)
        }
        return nil
    }

    /// The install folder's Windows programs for the Program picker: every .exe up to
    /// six folders deep (linked folders are not followed), at most 400, sorted.
    static func programs(in root: URL) -> [String] {
        let fm = FileManager.default
        var found: [String] = []
        func walk(_ url: URL, _ prefix: String, _ depth: Int) {
            guard depth <= 6, let names = try? fm.contentsOfDirectory(atPath: url.path) else { return }
            for name in names.sorted() where !name.hasPrefix(".") && found.count < 400 {
                let child = url.appendingPathComponent(name)
                let relative = prefix.isEmpty ? name : prefix + "/" + name
                var isDirectory: ObjCBool = false
                guard fm.fileExists(atPath: child.path, isDirectory: &isDirectory) else { continue }
                if isDirectory.boolValue {
                    if (try? fm.destinationOfSymbolicLink(atPath: child.path)) == nil { walk(child, relative, depth + 1) }
                } else if child.pathExtension.lowercased() == "exe" {
                    found.append(relative)
                }
            }
        }
        walk(root, "", 0)
        return found.sorted { $0.localizedStandardCompare($1) == .orderedAscending }
    }

    /// The program a Steam game's library pills describe (32-bit or 64-bit, graphics
    /// API), found as "The game" finds it: the user's pick while it is installed, else
    /// Steam's launch configuration, else the install folder's only program; nil when
    /// none is known (the card then shows only the install size).
    static func program(picked: String?, options: [SteamLaunchOption]?, installFolder root: URL) -> String? {
        if let picked, !picked.isEmpty, let found = onDisk(picked, in: root, directory: false) { return found }
        if let options, let choice = choose(options, installFolder: root) { return choice.program }
        let found = programs(in: root)
        return found.count == 1 ? found[0] : nil
    }

    /// Why Play is not offered for "The game" yet, or nil. No Steam client or sign-in
    /// is involved; the game's own program must be chosen.
    static func blocker(installed: Bool, program: String?, updating: Bool = false) -> String? {
        if !installed { return "Steam does not list this game as fully installed yet." }
        if updating { return "This game is being downloaded. Play is available when it is done." }
        if (program ?? "").isEmpty { return "Choose the program to start in Game details › Steam › Program." }
        return nil
    }
}

// MARK: - Model

/// The games Steam has installed in the prefix (Dock's discovery, off the main
/// thread), with the build each Madeira-managed install records.
@MainActor final class SteamGamesModel: ObservableObject {
    static let shared = SteamGamesModel()
    @Published private(set) var games: [DockGame] = []
    /// `buildid` of each install in Madeira's own library folder, by App ID.
    @Published private(set) var builds: [Int: Int] = [:]
    private var scanning = false
    /// A refresh was asked for while a scan ran (an install record was just
    /// written): scan again once it ends.
    private var rescan = false
    private var lastCount = -1

    /// Reads the install records again, off the main thread.
    func refresh() {
        guard MadeiraDock.enabled else { return }
        guard !scanning else { rescan = true; return }
        scanning = true
        let drive = MadeiraDock.drive
        Task.detached(priority: .utility) {
            var scanned = Set<String>()
            let found = MadeiraDock.games(drive: drive, didScan: { scanned.insert($0.lowercased()) })
            let scannedLibraries = scanned
            var builds: [Int: Int] = [:]
            for game in found where SteamInstallPaths.isManaged(library: game.library) && game.installed {
                if let build = SteamInstallFiles.buildID(appID: game.id, steamApps: drive.appendingPathComponent(game.library)) {
                    builds[game.id] = build
                }
            }
            let recorded = builds
            await MainActor.run {
                self.scanning = false
                let again = self.rescan
                self.rescan = false
                ExternalStorage.shared.remember(found, scanned: scannedLibraries)
                let offline = ExternalStorage.shared.offlineGames.filter { old in !found.contains { $0.id == old.id } }
                let visible = (found + offline).sorted { $0.name.localizedStandardCompare($1.name) == .orderedAscending }
                if self.games != visible { self.games = visible }
                if self.builds != recorded { self.builds = recorded }
                if found.count != self.lastCount {
                    self.lastCount = found.count
                    LogStore.shared.log("[steam-games] installed=\(found.count) ready=\(found.filter(\.installed).count)")
                }
                if again { self.refresh() }
            }
        }
    }
}

// MARK: - Library section

private struct SteamGameSelection: Identifiable { let id: Int }

/// The library's Steam section, laid out as the fork's sectioned library: under
/// the **Steam** title the games being downloaded and the games Steam has
/// installed in the prefix (the title collapses them), then the account's
/// other games under **Not installed**, which folds on its own. The library's
/// **Other games** section (LibraryView) follows. An installed game opens its
/// Game details page (the library's own, LibraryDetail, with the Steam section
/// below), where Play starts it through Madeira Dock; a game that is not
/// installed opens its download sheet. Cards follow the library's layout, and
/// installed games its Sort by choice. Pull down on the library to read the
/// install records and the account's library again.
struct SteamGamesSection: View {
    /// Which half the library asks for: the installed games under the Steam
    /// title, the Not installed group, or both together (the old layout).
    enum Part { case all, installed, notInstalled }
    let search: String
    /// The library's layout and Sort by choices and its width (LibraryView).
    var layout = "cards"
    var sort = "played"
    var width: CGFloat = 390
    var part: Part = .all
    var focused: UUID? = nil
    /// Opens a game's Game details page (LibraryView's details sheet).
    let open: (LibraryEntry) -> Void
    @ObservedObject private var model = SteamGamesModel.shared
    @ObservedObject private var steam = SteamOwnedLibrary.shared
    @ObservedObject private var library = LibraryModel.shared
    @Environment(\.scenePhase) private var scenePhase
    // Keep the Steam title's collapsed state; Not installed starts closed each launch.
    @AppStorage("madeiraLibraryHideInstalled") private var hideInstalled = false
    @State private var showUninstalled = false
    @State private var selected: SteamGameSelection?
    @State private var showSignIn = false

    /// MADEIRA_LIBRARY_COLLAPSE=0: the section titles do not collapse.
    static var collapsible: Bool { MadeiraConfig.flag("MADEIRA_LIBRARY_COLLAPSE") }
    private var libraryEnabled: Bool { SteamOwnedLibrary.enabled }

    /// Whether the library shows this section, and with it the sectioned
    /// layout (the games you added then sit under Other games).
    /// True when the account has installed or downloading games: the library
    /// then shows them first and its own games after; otherwise its own games
    /// come first and the Steam section (sign-in, Not installed) follows.
    @MainActor static var hasInstalled: Bool {
        let library = SteamOwnedLibrary.enabled, account = SteamOwnedLibrary.shared
        let owned = library ? account.owned : []
        let items = SteamGamesRules.items(installed: SteamGamesModel.shared.games, owned: owned, search: "")
        let groups = SteamGamesRules.groups(items, downloading: Set(account.downloads.keys))
        return !groups.installed.isEmpty || !groups.downloading.isEmpty
    }

    @MainActor static var shown: Bool {
        let library = SteamOwnedLibrary.enabled, account = SteamOwnedLibrary.shared
        let owned = library ? account.owned : []
        let total = SteamGamesRules.items(installed: SteamGamesModel.shared.games, owned: owned, search: "").count
        return SteamGamesRules.showsSection(dock: MadeiraDock.enabled, library: library,
                                            signedIn: library && account.signedIn, count: total)
    }

    /// Pull to refresh on the library: the install records again and, when
    /// signed in, the account's library.
    @MainActor static func refresh() async {
        SteamGamesModel.shared.refresh()
        if SteamOwnedLibrary.enabled && SteamOwnedLibrary.shared.signedIn {
            await SteamOwnedLibrary.shared.refreshLibrary(interactive: true)
            await SteamOwnedLibrary.shared.checkForUpdates(interactive: true)
        }
    }

    /// Sort by data from the Steam games' library entries.
    private var recorded: [Int: SteamGamesRules.Recorded] {
        var result: [Int: SteamGamesRules.Recorded] = [:]
        for (position, entry) in library.entries.enumerated() {
            if let appID = entry.steamAppID {
                result[appID] = SteamGamesRules.Recorded(lastPlayed: entry.lastPlayed, bytes: entry.folderBytes, position: position)
            }
        }
        return result
    }

    var body: some View {
        let owned = libraryEnabled ? steam.owned : []
        let signedIn = libraryEnabled && steam.signedIn
        let entriesByAppID = Dictionary(library.entries.compactMap { entry in entry.steamAppID.map { ($0, entry) } },
                                        uniquingKeysWith: { first, _ in first })
        let items = SteamGamesRules.items(installed: model.games, owned: owned, search: search)
        let groups = SteamGamesRules.groups(items, downloading: Set(steam.downloads.keys))
        let installed = SteamGamesRules.sorted(groups.installed, by: sort, recorded: recorded)
        let collapsible = Self.collapsible
        Group {
            if Self.shown {
                VStack(alignment: .leading, spacing: 14) {
                    if part != .notInstalled {
                    LibrarySectionHeader(title: "Steam", count: installed.count,
                                         collapsed: collapsible ? $hideInstalled : nil) {
                        if steam.refreshing { ProgressView().accessibilityLabel("Refreshing Steam library") }
                        else if steam.checkingUpdates { ProgressView().accessibilityLabel("Checking for game updates") }
                    }
                    // Signed out: the account's games need a sign-in; say so here rather
                    // than hiding the section until someone finds Settings › Steam.
                    if SteamGamesRules.showsSignIn(library: libraryEnabled, signedIn: steam.signedIn) {
                        SteamSignInCard { showSignIn = true }
                    }
                    if signedIn && steam.signInRejected {
                        SteamReauthCard { showSignIn = true }
                    }
                    if part != .notInstalled && signedIn {
                        let pendingUpdates = steam.availableUpdates
                        let eligibleUpdates = pendingUpdates.filter {
                            SteamCompatibilityPrompt(appID: $0, action: .download, proceed: {}) == nil
                        }
                        if !pendingUpdates.isEmpty {
                            HStack(spacing: 10) {
                                Image(systemName: "arrow.down.circle.fill").foregroundStyle(.tint)
                                VStack(alignment: .leading, spacing: 2) {
                                    Text("\(pendingUpdates.count) update\(pendingUpdates.count == 1 ? "" : "s") available")
                                        .font(.subheadline.weight(.semibold))
                                    let knownBytes = pendingUpdates.compactMap { steam.updateStatuses[$0]?.deltaPlan?.downloadCompressedBytes }
                                    if knownBytes.count == pendingUpdates.count {
                                        Text("About \(formatBytes(Int64(clamping: knownBytes.reduce(0, +)))) to download")
                                            .font(.caption).foregroundStyle(.secondary)
                                    } else if eligibleUpdates.count < pendingUpdates.count {
                                        Text("Games with compatibility notices must be updated individually.")
                                            .font(.caption).foregroundStyle(.secondary)
                                    }
                                }
                                Spacer(minLength: 6)
                                Button("Update all") { steam.updateAll(appIDs: eligibleUpdates) }
                                    .buttonStyle(.borderedProminent).controlSize(.small)
                                    .disabled(eligibleUpdates.isEmpty)
                            }
                            .padding(.horizontal, 12).padding(.vertical, 10)
                            .background(Color(uiColor: .secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 12))
                        }
                    }
                    // Saves that differ on the two sides wait for a choice on the game's page.
                    // A line here, not an alert: an alert would close a page that is open.
                    if SteamOwnedLibrary.cloudEnabled, !steam.cloudUndecided.isEmpty {
                        let names = steam.cloudUndecided.compactMap { id in model.games.first { $0.id == id }?.name }
                        Label("Steam Cloud: \(names.joined(separator: ", ")) \(names.count == 1 ? "has" : "have") saves that differ from this device's. Open the game's details to choose which to keep.",
                              systemImage: "exclamationmark.icloud")
                            .font(.footnote).foregroundStyle(.orange)
                    }
                    if let waiting = steam.cloudWaitingFor {
                        HStack(spacing: 8) {
                            ProgressView()
                            Text("Syncing \(model.games.first { $0.id == waiting }?.name ?? "the game")'s Steam Cloud saves, then starting it…")
                        }.font(.footnote).foregroundStyle(.secondary)
                    }
                    if hideInstalled && collapsible {
                        EmptyView()
                    } else if !groups.downloading.isEmpty || !installed.isEmpty {
                        LibraryCells(items: groups.downloading + installed, layout: layout, width: width) { item, list, dense in
                            cell(item, list: list, dense: dense, entry: entriesByAppID[item.id])
                        }
                    } else if signedIn && !steam.refreshing && groups.notInstalled.isEmpty && search.isEmpty {
                        Text(steam.libraryUpdated == nil ? "Pull down to load your Steam library."
                             : "No Windows games were found in this Steam library.").foregroundStyle(.secondary)
                    }
                    }
                    if part != .installed && signedIn && !groups.notInstalled.isEmpty {
                        Button {
                            showUninstalled.toggle()
                        } label: {
                            HStack(spacing: 10) {
                                Image(systemName: "icloud.and.arrow.down")
                                    .font(.subheadline.weight(.semibold)).foregroundStyle(.secondary)
                                Text("Not installed").font(.headline)
                                Text("\(groups.notInstalled.count)")
                                    .font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                                    .padding(.horizontal, 8).padding(.vertical, 3)
                                    .background(.secondary.opacity(0.12), in: Capsule())
                                Spacer()
                                Image(systemName: "chevron.right").font(.caption.weight(.semibold))
                                    .rotationEffect(.degrees(showUninstalled ? 90 : 0)).foregroundStyle(.secondary)
                                    .animation(UIAccessibility.isReduceMotionEnabled ? nil : .easeInOut(duration: 0.18), value: showUninstalled)
                            }
                            .padding(.horizontal, 14).padding(.vertical, 4)
                            .frame(minHeight: 46)
                            .background(Color(uiColor: .secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                            .contentShape(Rectangle())
                        }.buttonStyle(.plain)
                            .accessibilityValue(showUninstalled ? "Shown" : "Hidden")
                        // Only create cards and their artwork loaders while expanded.
                        if showUninstalled {
                            LibraryCells(items: groups.notInstalled, layout: layout, width: width) { item, list, dense in
                                cell(item, list: list, dense: dense)
                            }
                        }
                    }
                }
            } else {
                // Nothing to show yet: an empty placeholder keeps the scan below running.
                Color.clear.frame(height: 0).accessibilityHidden(true)
            }
        }
        // The library reappears after every session, so this also rereads after a game.
        .onAppear {
            model.refresh()
            if libraryEnabled {
                steam.start(); steam.reconcileSession()
                if steam.signedIn { Task { await steam.checkForUpdates(interactive: false) } }
            }
        }
        .onChange(of: scenePhase) { _, phase in
            if phase == .active {
                model.refresh()
                if libraryEnabled {
                    steam.reconcileSession()
                    if steam.signedIn { Task { await steam.checkForUpdates(interactive: false) } }
                }
            }
        }
        .sheet(item: $selected) { selection in
            SteamGameSheet(appID: selection.id) { entry in
                // Let the download sheet finish dismissing before presenting the details page.
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.45) { open(entry) }
            }
        }
        .sheet(isPresented: $showSignIn) { SteamSignInView(reauthenticate: steam.signInRejected) }
        .alert("Steam", isPresented: Binding(get: { steam.error != nil }, set: { if !$0 { steam.error = nil } })) {
            if steam.signInRejected {
                Button("Sign In Again") { steam.error = nil; showSignIn = true }
            }
            Button("OK", role: .cancel) { steam.error = nil }
        } message: { Text(steam.error ?? "") }
    }

    private func cell(_ item: SteamGamesRules.Item, list: Bool, dense: Bool, entry: LibraryEntry? = nil) -> some View {
        Button { select(item) } label: { SteamGameCell(item: item, list: list, dense: dense, precomputedEntry: entry) }
            .libraryCardButtonStyle(grid: !list)
            .modifier(ExternalGameAppearance(relative: item.installed?.library ?? ""))
            .id(item.installed.map { library.steamEntry($0, title: item.name).id })
            .overlay(RoundedRectangle(cornerRadius: 16).stroke(
                item.installed.map { library.steamEntry($0, title: item.name).id == focused } == true
                    ? Color.accentColor : .clear, lineWidth: 3))
    }

    /// An installed game (by Madeira's download or by Steam's client) opens its
    /// Game details page; any other game opens its download sheet.
    private func select(_ item: SteamGamesRules.Item) {
        if let installed = item.installed {
            open(LibraryModel.shared.steamEntry(installed, title: item.name))
        } else {
            selected = SteamGameSelection(id: item.id)
        }
    }
}

/// The signed-out Steam section's invitation to sign in.
struct SteamSignInCard: View {
    var signIn: () -> Void
    var body: some View {
        Button(action: signIn) {
            HStack(spacing: 14) {
                Image(systemName: "person.crop.circle.badge.plus").font(.system(size: 30)).foregroundStyle(.tint)
                VStack(alignment: .leading, spacing: 4) {
                    Text("Sign in to Steam").font(.headline)
                    Text("See your Steam games here and install them without leaving Madeira.")
                        .font(.subheadline).foregroundStyle(.secondary).multilineTextAlignment(.leading)
                }
                Spacer(minLength: 0)
                Image(systemName: "chevron.right").font(.caption.weight(.semibold)).foregroundStyle(.tertiary)
            }.padding(14)
                .background(Color(uiColor: .secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 16))
        }.buttonStyle(.plain)
    }
}

/// Shown while a stored sign-in was rejected by Steam, so cached games stay visible
/// clearly marked as stale and one tap renews the session to load new purchases.
struct SteamReauthCard: View {
    var signIn: () -> Void
    var body: some View {
        Button(action: signIn) {
            HStack(spacing: 14) {
                Image(systemName: "person.crop.circle.badge.exclamationmark")
                    .font(.system(size: 30)).foregroundStyle(.orange)
                VStack(alignment: .leading, spacing: 4) {
                    Text("Steam sign-in expired").font(.headline)
                    Text("Showing cached games only. Tap to sign in again and load newly purchased games.")
                        .font(.subheadline).foregroundStyle(.secondary).multilineTextAlignment(.leading)
                }
                Spacer(minLength: 0)
                Image(systemName: "chevron.right").font(.caption.weight(.semibold)).foregroundStyle(.tertiary)
            }.padding(14)
                .background(Color(uiColor: .secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 16))
        }.buttonStyle(.plain)
    }
}

// MARK: - Artwork

/// Shared, proxy-aware, off-main-thread Steam cover loader and cache.
/// Decodes and downsamples covers in the background, pre-bakes the soft center
/// blur spot for uninstalled cards into a single flat image, and shares one
/// bounded URLSession pool across bursts without leaving idle sessions open.
actor SteamArtworkStore {
    static let shared = SteamArtworkStore()

    nonisolated(unsafe) private static let memoryCache: NSCache<NSString, UIImage> = {
        let cache = NSCache<NSString, UIImage>()
        cache.countLimit = 320
        return cache
    }()
    nonisolated private static let ciContext = CIContext(options: [.useSoftwareRenderer: false])
    private static let maxConcurrentDownloads = 6
    private static let diskFolder: URL = {
        let base = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first
            ?? FileManager.default.temporaryDirectory
        return base.appendingPathComponent("SteamArtwork", isDirectory: true)
    }()

    private var burstSession: URLSession?
    private var burstProxyKey: String?
    private var activeFetches = 0
    private var activeDownloads = 0
    private var downloadWaiters: [CheckedContinuation<Void, Never>] = []
    private var inFlightData: [String: Task<Data?, Never>] = [:]

    nonisolated static func cachedImage(appID: Int, blurred: Bool) -> UIImage? {
        memoryCache.object(forKey: (blurred ? "blur-\(appID)" : "art-\(appID)") as NSString)
    }

    nonisolated static func cachedGlowImage(appID: Int) -> UIImage? {
        memoryCache.object(forKey: "glow-\(appID)" as NSString)
    }

    func artworkImage(appID: Int, urls: [URL], blurred: Bool) async -> UIImage? {
        if let hit = Self.cachedImage(appID: appID, blurred: blurred) { return hit }
        if blurred, let sharp = Self.cachedImage(appID: appID, blurred: false) {
            let spot = Self.bakeBlurSpot(from: sharp) ?? sharp
            Self.memoryCache.setObject(spot, forKey: "blur-\(appID)" as NSString)
            return spot
        }
        guard !urls.isEmpty else { return nil }
        guard let data = await loadImageData(appID: appID, urls: urls) else { return nil }
        guard !Task.isCancelled else { return nil }
        guard let sharp = Self.downsampleImage(from: data, maxPixelSize: 420) else { return nil }
        Self.memoryCache.setObject(sharp, forKey: "art-\(appID)" as NSString)
        if blurred {
            let spot = Self.bakeBlurSpot(from: sharp) ?? sharp
            Self.memoryCache.setObject(spot, forKey: "blur-\(appID)" as NSString)
            return spot
        }
        return sharp
    }

    func glowImage(appID: Int, urls: [URL]) async -> UIImage? {
        if let hit = Self.cachedGlowImage(appID: appID) { return hit }
        if let sharp = Self.cachedImage(appID: appID, blurred: false) {
            let small = Self.downsample(image: sharp, width: 96) ?? sharp
            Self.memoryCache.setObject(small, forKey: "glow-\(appID)" as NSString)
            return small
        }
        guard !urls.isEmpty, let data = await loadImageData(appID: appID, urls: urls) else { return nil }
        guard !Task.isCancelled, let small = Self.downsampleImage(from: data, maxPixelSize: 160) else { return nil }
        Self.memoryCache.setObject(small, forKey: "glow-\(appID)" as NSString)
        return small
    }

    private func loadImageData(appID: Int, urls: [URL]) async -> Data? {
        let key = "\(appID)-\(Self.fnv1a64(urls.first?.absoluteString ?? ""))"
        let file = Self.diskFolder.appendingPathComponent("\(key).jpg")
        if let data = try? Data(contentsOf: file), !data.isEmpty {
            return data
        }
        if let existing = inFlightData[key] {
            return await existing.value
        }
        let task = Task<Data?, Never> { [weak self] in
            guard let self else { return nil }
            return await self.downloadAndSave(urls: urls, file: file)
        }
        inFlightData[key] = task
        let data = await task.value
        inFlightData[key] = nil
        return data
    }

    private func downloadAndSave(urls: [URL], file: URL) async -> Data? {
        guard await acquireDownloadSlot() else { return nil }
        defer { releaseDownloadSlot() }
        let session = await acquireSession()
        defer { releaseSession() }

        for url in urls {
            if Task.isCancelled { return nil }
            var request = URLRequest(url: url)
            request.timeoutInterval = 15
            do {
                let (data, response) = try await session.data(for: request)
                guard let http = response as? HTTPURLResponse, http.statusCode == 200,
                      !data.isEmpty, data.count <= 8 * 1024 * 1024,
                      let thumb = Self.downsampleImage(from: data, maxPixelSize: 420),
                      let jpeg = thumb.jpegData(compressionQuality: 0.86) else { continue }
                try? FileManager.default.createDirectory(at: Self.diskFolder, withIntermediateDirectories: true)
                try? jpeg.write(to: file, options: .atomic)
                return jpeg
            } catch {
                if Task.isCancelled { return nil }
            }
        }
        return nil
    }

    private func acquireDownloadSlot() async -> Bool {
        while activeDownloads >= Self.maxConcurrentDownloads {
            if Task.isCancelled { return false }
            await withCheckedContinuation { continuation in
                downloadWaiters.append(continuation)
            }
        }
        if Task.isCancelled { return false }
        activeDownloads += 1
        return true
    }

    private func releaseDownloadSlot() {
        activeDownloads = max(0, activeDownloads - 1)
        if !downloadWaiters.isEmpty {
            downloadWaiters.removeFirst().resume()
        }
    }

    private func acquireSession() async -> URLSession {
        activeFetches += 1
        let (proxyKey, config) = await MainActor.run {
            let proxy = NetworkProxySettings.shared
            let key = proxy.isAppActive ? "\(proxy.type):\(proxy.cleanHost):\(proxy.port)" : "direct"
            let config = URLSessionConfiguration.default
            config.timeoutIntervalForRequest = 15
            config.timeoutIntervalForResource = 25
            config.httpMaximumConnectionsPerHost = 6
            proxy.apply(to: config)
            return (key, config)
        }
        // Keep the pool lookup and creation in one actor turn. Suspending between
        // them lets overlapping cover requests create and abandon separate pools.
        if let burstSession, burstProxyKey == proxyKey {
            return burstSession
        }
        burstSession?.finishTasksAndInvalidate()
        let created = URLSession(configuration: config)
        burstSession = created
        burstProxyKey = proxyKey
        return created
    }

    private func releaseSession() {
        activeFetches = max(0, activeFetches - 1)
        if activeFetches == 0, let session = burstSession {
            burstSession = nil
            burstProxyKey = nil
            session.finishTasksAndInvalidate()
        }
    }

    nonisolated private static func fnv1a64(_ text: String) -> String {
        var hash: UInt64 = 14_695_981_039_346_656_037
        for byte in text.utf8 {
            hash ^= UInt64(byte)
            hash &*= 1_099_511_628_211
        }
        return String(format: "%016llx", hash)
    }

    nonisolated private static func downsampleImage(from data: Data, maxPixelSize: Int) -> UIImage? {
        guard let source = CGImageSourceCreateWithData(data as CFData, nil) else { return nil }
        let options: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceShouldCacheImmediately: true,
            kCGImageSourceThumbnailMaxPixelSize: maxPixelSize,
        ]
        guard let cg = CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary) else { return nil }
        return UIImage(cgImage: cg)
    }

    nonisolated private static func downsample(image: UIImage, width: CGFloat) -> UIImage? {
        guard image.size.width > 0, image.size.height > 0 else { return nil }
        let size = CGSize(width: width, height: (width * image.size.height / image.size.width).rounded())
        let format = UIGraphicsImageRendererFormat()
        format.scale = 1
        return UIGraphicsImageRenderer(size: size, format: format).image { _ in
            image.draw(in: CGRect(origin: .zero, size: size))
        }
    }

    /// Pre-renders the soft center blur spot once off the main thread so uninstalled
    /// cards display a single flat bitmap instead of three live blurred view layers.
    nonisolated private static func bakeBlurSpot(from image: UIImage) -> UIImage? {
        guard let cg = image.cgImage else { return nil }
        let input = CIImage(cgImage: cg)
        let extent = input.extent
        let side = min(extent.width, extent.height)
        guard side > 8 else { return nil }
        let blurred = input.clampedToExtent()
            .applyingGaussianBlur(sigma: Double(side) * 0.025)
            .cropped(to: extent)
        guard let radial = CIFilter(name: "CIRadialGradient", parameters: [
            "inputCenter": CIVector(x: extent.midX, y: extent.midY),
            "inputRadius0": Double(side) * 0.16,
            "inputRadius1": Double(side) * 0.52,
            "inputColor0": CIColor.white,
            "inputColor1": CIColor.clear,
        ])?.outputImage?.cropped(to: extent) else { return nil }
        let composited = blurred.applyingFilter("CIBlendWithMask", parameters: [
            kCIInputBackgroundImageKey: input,
            kCIInputMaskImageKey: radial,
        ])
        guard let rendered = ciContext.createCGImage(composited, from: extent) else { return nil }
        return UIImage(cgImage: rendered, scale: image.scale, orientation: image.imageOrientation)
    }
}

/// A game's artwork: loaded off the main thread through SteamArtworkStore (with a
/// pre-baked center blur spot for uninstalled games when card effects are enabled).
struct SteamGameArtwork: View {
    let appID: Int
    /// A game that is not downloaded: no controller glyph while the artwork loads (the
    /// card draws its download glyph instead), and a soft circle of blur in the middle
    /// of the art for that glyph to sit on.
    var notDownloaded = false
    @ObservedObject private var steam = SteamOwnedLibrary.shared
    @ObservedObject private var cardEffects = CardEffectsSetting.shared
    @State private var image: UIImage?

    var body: some View {
        let wantsBlur = notDownloaded && cardEffects.on
        let urls = SteamGamesRules.artwork(appID: appID) { steam.game($0) }
        let displayed = image ?? SteamArtworkStore.cachedImage(appID: appID, blurred: wantsBlur)
        GeometryReader { geometry in
            ZStack {
                Color(uiColor: .secondarySystemFill)
                if !notDownloaded {
                    Image(systemName: "gamecontroller.fill").font(.largeTitle).foregroundStyle(.secondary)
                }
                if let displayed {
                    Image(uiImage: displayed).resizable().scaledToFill()
                        .frame(width: geometry.size.width, height: geometry.size.height).clipped()
                }
            }
            .frame(width: geometry.size.width, height: geometry.size.height).clipped()
        }
        .accessibilityHidden(true)
        .task(id: "\(appID)-\(wantsBlur)-\(urls.first?.absoluteString ?? "")", priority: .utility) {
            if let cached = SteamArtworkStore.cachedImage(appID: appID, blurred: wantsBlur) {
                image = cached
                return
            }
            image = await SteamArtworkStore.shared.artworkImage(appID: appID, urls: urls, blurred: wantsBlur)
        }
    }
}

// MARK: - Cards

private func formatBytes(_ bytes: Int64) -> String {
    ByteCountFormatter.string(fromByteCount: max(0, bytes), countStyle: .file)
}

private extension SteamOwnedLibrary.Download {
    var transfer: SteamGamesRules.Transfer {
        switch state {
        case .queued: return .queued
        case .active: return .active(percent: Int(progress.fraction * 100))
        case .paused: return .paused
        case .failed: return .failed
        }
    }
}

/// A game's card, or its row in the library's list layouts (as the fork's
/// library rows: artwork, name, state and playtime, or the download's progress).
struct SteamGameCell: View {
    let item: SteamGamesRules.Item
    var list = false
    var dense = false
    var precomputedEntry: LibraryEntry? = nil
    @ObservedObject private var steam = SteamOwnedLibrary.shared
    @ObservedObject private var games = SteamGamesModel.shared
    private var library: LibraryModel { LibraryModel.shared }

    var body: some View {
        let download = steam.downloads[item.id]
        let status = SteamGamesRules.status(installed: item.installed, transfer: download?.transfer,
                                            updateAvailable: steam.updateAvailable(appID: item.id, installedBuild: games.builds[item.id]))
        // An installed game's format (bits, graphics API, size) is kept on its library entry.
        let entry = precomputedEntry ?? library.entries.first { $0.steamAppID == item.id }
        let notDownloaded = item.installed?.installed != true && download == nil
        Group {
            if list && dense {
                // One short row per game.
                HStack(spacing: 10) {
                    SteamGameArtwork(appID: item.id, notDownloaded: notDownloaded).frame(width: 28, height: 42)
                        .overlay { if notDownloaded { notDownloadedFace(.caption) } }
                        .clipShape(RoundedRectangle(cornerRadius: 5))
                    VStack(alignment: .leading, spacing: 2) {
                        Text(item.name).font(.subheadline.weight(.semibold)).lineLimit(1)
                        if let download { SteamDownloadStatus(download: download) }
                        else if let summary = steam.playtime[item.id]?.summary {
                            Text(summary).font(.caption2).foregroundStyle(.secondary).lineLimit(1)
                        }
                    }
                    Spacer(minLength: 6)
                    pills(status, entry).fixedSize()
                }.padding(.horizontal, 8).padding(.vertical, 5)
                    .background(Color(uiColor: .secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 10))
            } else if list {
                HStack(spacing: 14) {
                    SteamGameArtwork(appID: item.id, notDownloaded: notDownloaded).frame(width: 48, height: 72)
                        .overlay { overlay(download) }
                        .overlay { if notDownloaded { notDownloadedFace(.title3) } }
                        .clipShape(RoundedRectangle(cornerRadius: 8))
                    VStack(alignment: .leading, spacing: 8) {
                        Text(item.name).font(.headline).lineLimit(2)
                        if let download { SteamDownloadStatus(download: download) } else { pills(status, entry) }
                        if download == nil, let summary = steam.playtime[item.id]?.summary {
                            Text(summary).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                        }
                    }
                    Spacer(minLength: 0)
                    Image(systemName: "chevron.right").font(.caption.weight(.semibold)).foregroundStyle(.tertiary)
                }.padding(10).background(Color(uiColor: .secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 16))
            } else {
                VStack(alignment: .leading, spacing: 6) {
                    SteamGameArtwork(appID: item.id, notDownloaded: notDownloaded).aspectRatio(2.0 / 3.0, contentMode: .fit)
                        .overlay { overlay(download) }
                        .overlay { if notDownloaded { notDownloadedFace(.largeTitle) } }
                        .clipShape(RoundedRectangle(cornerRadius: 12))
                        .modifier(LibraryCardArtworkPress { pressed, bounds in
                            notDownloaded ? nil : AmbientGlowItem(id: "steam-\(item.id)", seed: item.id, art: .steam(item.id),
                                                                  dimmed: false, pressed: pressed, bounds: bounds)
                        })
                    Text(item.name).font(.subheadline.weight(.semibold)).lineLimit(2)
                    pills(status, entry)
                    if let played = steam.playtime[item.id]?.played {
                        Text(played).font(.caption2).foregroundStyle(.secondary).lineLimit(1)
                    }
                }.padding(4)
            }
        }
        .foregroundStyle(.primary)
        .accessibilityElement(children: .combine)
        // Read once per install folder, build and picked program, and again when Steam's
        // launch configuration arrives (LibraryModel.refreshSteamMetadata).
        .task(id: status.showsFormat
              ? "\(item.id) \(item.installed?.windowsInstallPath ?? "") \(games.builds[item.id] ?? 0) \(entry?.steamProgram ?? "") \(steam.game(item.id)?.launches != nil)"
              : "idle", priority: .utility) {
            if status.showsFormat, let game = item.installed { await library.refreshSteamMetadata(game, title: item.name) }
        }
    }

    /// An installed game shows the pills of any library game (bits, graphics API,
    /// size, and "Update" when a newer build exists); any other state its badge.
    @ViewBuilder private func pills(_ status: SteamGamesRules.Status, _ entry: LibraryEntry?) -> some View {
        if status.showsFormat, let entry {
            LibraryBadges(entry: entry, note: status.badge).foregroundStyle(.secondary)
        } else if let text = status.badge {
            badge(text)
        }
    }

    private func badge(_ text: String) -> some View {
        Text(text)
            .font(.caption2.weight(.medium)).lineLimit(1)
            .padding(.horizontal, 5).padding(.vertical, 4)
            .background(.secondary.opacity(0.12), in: RoundedRectangle(cornerRadius: 6))
            .foregroundStyle(.secondary)
    }

    /// A game that is not downloaded: its artwork dimmed with black, which darkens it
    /// in light and dark mode alike (fading it instead lightened it in light mode and
    /// let the placeholder controller show through the art), under an iCloud-style
    /// download glyph at half opacity. The artwork blurs softly under the glyph
    /// (SteamArtworkBlurSpot).
    private func notDownloadedFace(_ font: Font) -> some View {
        ZStack {
            Color.black.opacity(0.4)
            Image(systemName: "icloud.and.arrow.down").font(font.weight(.medium))
                .foregroundStyle(.white.opacity(0.5))
        }
    }

    @ViewBuilder private func overlay(_ download: SteamOwnedLibrary.Download?) -> some View {
        if let download {
            ZStack {
                Color.black.opacity(0.45)
                if download.isChecking || download.currentVerification != nil {
                    ProgressView(value: download.currentVerification?.fraction)
                        .progressViewStyle(.circular).tint(.yellow)
                } else {
                    switch download.state {
                    case .active:
                        ProgressView(value: download.progress.fraction).progressViewStyle(.circular).tint(.white)
                    case .queued: Image(systemName: "clock").font(.title2).foregroundStyle(.white)
                    case .paused: Image(systemName: "pause.circle.fill").font(.title).foregroundStyle(.white)
                    case .failed: Image(systemName: "exclamationmark.triangle.fill").font(.title2).foregroundStyle(.yellow)
                    }
                }
            }
        }
    }
}

/// Progress, speed and the state of one download.
struct SteamDownloadStatus: View {
    let download: SteamOwnedLibrary.Download
    private var verification: SteamInstallRecovery.Progress? { download.currentVerification }
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            if download.isChecking || verification != nil {
                if let progress = verification {
                    ProgressView(value: progress.fraction)
                } else {
                    ProgressView("Preparing verification…")
                }
            } else {
                ProgressView(value: download.progress.fraction)
            }
            Text(caption).font(.caption).foregroundStyle(.secondary).monospacedDigit()
            if download.isChecking {
                Label("Resume will be available when verification finishes.", systemImage: "exclamationmark.triangle.fill")
                    .font(.caption).foregroundStyle(.yellow)
            } else if let recovery = download.recovery {
                Text(recovery).font(.caption).foregroundStyle(.secondary)
            }
        }
    }
    private var caption: String {
        if download.isChecking || verification != nil {
            guard let progress = verification else { return "Reading verification information…" }
            let percent = Int(progress.fraction * 100)
            let checked = ByteCountFormatter.string(fromByteCount: Int64(clamping: progress.checkedBytes), countStyle: .file)
            let total = ByteCountFormatter.string(fromByteCount: Int64(clamping: progress.totalBytes), countStyle: .file)
            return "Verifying \(percent)% · \(checked) of \(total) · \(progress.checkedChunks) of \(progress.totalChunks) blocks checked"
        }
        let p = download.progress
        switch download.state {
        case .queued: return "Waiting to start…"
        case .paused: return p.totalBytes > 0 ? "Paused at \(Int(p.fraction * 100))%" : "Paused"
        case .failed(let message): return message
        case .active:
            switch p.phase {
            case .preparing: return "Preparing download…"
            case .finishing:
                if p.removedFiles > 0 {
                    return "Finishing… removing \(p.removedFiles) obsolete file\(p.removedFiles == 1 ? "" : "s")"
                }
                return "Finishing…"
            case .downloading:
                var parts: [String]
                if p.isDeltaUpdate, p.networkTotalBytes > 0 {
                    parts = ["\(Int(p.fraction * 100))%", "\(formatBytes(Int64(clamping: p.networkDoneBytes))) of \(formatBytes(Int64(clamping: p.networkTotalBytes)))"]
                    if p.reusedBytes > 0 {
                        parts.append("\(formatBytes(Int64(clamping: p.reusedBytes))) reused")
                    }
                } else {
                    parts = ["\(Int(p.fraction * 100))%", "\(formatBytes(Int64(clamping: p.doneBytes))) of \(formatBytes(Int64(clamping: p.totalBytes)))"]
                }
                if p.bytesPerSecond.isFinite, p.bytesPerSecond > 0, p.bytesPerSecond < Double(Int64.max) {
                    parts.append("\(formatBytes(Int64(p.bytesPerSecond)))/s")
                    if let remaining = p.remainingTime { parts.append("\(remaining) left") }
                }
                return parts.joined(separator: " · ")
            }
        }
    }
}

// MARK: - Known game compatibility

/// A per-attempt notice, keyed by Steam identity rather than a title or program name.
/// Continuing applies only to this action; future downloads and launches warn again.
struct SteamCompatibilityPrompt {
    enum Action {
        case download, launch

        var continueTitle: String {
            switch self {
            case .download: return "Download Anyway"
            case .launch: return "Launch Anyway"
            }
        }
    }

    let action: Action
    let proceed: () -> Void

    init?(appID: Int?, action: Action, proceed: @escaping () -> Void) {
        guard appID == 3527290 else { return nil }
        self.action = action
        self.proceed = proceed
    }

    var title: String { "PEAK is currently unplayable" }
    var message: String {
        """
        PEAK is not currently playable in iDeck. Menus and the airport may open, but entering a level can stall before a playable character appears.

        Observed in testing on an 8 GB iPad:
        • Long level loading coincided with Photon server timeouts. Reconnection and Steam authentication then failed; switching to offline play after a timeout did not recover gameplay.
        • Some runs exited unexpectedly while memory usage was high.
        • Prolonged loading kept the CPU and GPU busy, causing severe heating, screen dimming and reduced performance.
        • Null-reference errors appeared during save and bundle checks; their role in the loading problem is unconfirmed.

        Reduced texture settings and file-backed memory did not resolve level loading. The underlying causes have not been confirmed.
        """
    }
}

private struct SteamCompatibilityAlert: ViewModifier {
    @Binding var prompt: SteamCompatibilityPrompt?

    func body(content: Content) -> some View {
        content.alert(prompt?.title ?? "Game compatibility", isPresented: Binding(
            get: { prompt != nil }, set: { if !$0 { prompt = nil } }
        ), presenting: prompt) { request in
            Button("Cancel", role: .cancel) { prompt = nil }
            Button(request.action.continueTitle) {
                prompt = nil
                request.proceed()
            }
        } message: { request in
            Text(request.message)
        }
    }
}

extension View {
    func steamCompatibilityAlert(_ prompt: Binding<SteamCompatibilityPrompt?>) -> some View {
        modifier(SteamCompatibilityAlert(prompt: prompt))
    }
}

// MARK: - Download sheet

/// A game the account owns that is not installed: Install, Pause, Resume and
/// Cancel of its download. When the download finishes the sheet's button reads
/// Open, which opens the game's Game details page, where Play starts it.
struct SteamGameSheet: View {
    let appID: Int
    /// Opens the installed game's Game details page (after this sheet closes).
    var open: (LibraryEntry) -> Void
    @ObservedObject private var steam = SteamOwnedLibrary.shared
    @ObservedObject private var games = SteamGamesModel.shared
    @ObservedObject private var storage = ExternalStorage.shared
    @Environment(\.dismiss) private var dismiss
    @State private var freeSpace: Int64?
    @State private var partial = false
    @State private var confirmCancel = false
    @State private var compatibilityPrompt: SteamCompatibilityPrompt?
    @State private var selectedLibrary: String?

    private var installLocation: String { steam.installLibrary(appID, selecting: selectedLibrary) }
    private var locationAvailable: Bool { !storage.busy && DrivePaths.shared.problem(installLocation) == nil }

    var body: some View {
        let owned = SteamOwnedLibrary.enabled ? steam.owned : []
        let item = SteamGamesRules.items(installed: games.games, owned: owned, search: "").first { $0.id == appID }
        NavigationStack {
            Form {
                if let item {
                    Section {
                        HStack(spacing: 20) {
                            SteamGameArtwork(appID: appID).frame(width: 120, height: 180)
                                .clipShape(RoundedRectangle(cornerRadius: 14))
                            VStack(alignment: .leading, spacing: 12) {
                                Text(item.name).font(.title2.bold())
                                if let summary = steam.playtime[appID]?.summary {
                                    Text(summary).font(.subheadline).foregroundStyle(.secondary)
                                }
                                primaryAction(item)
                            }
                        }.padding(.vertical, 24)
                            .listRowBackground(
                                SteamGameArtwork(appID: appID).blur(radius: 4)
                                    .overlay(Color(uiColor: .secondarySystemGroupedBackground).opacity(0.55))
                                    .clipped()
                            )
                    }
                    if let download = steam.downloads[appID] {
                        Section("Download") {
                            SteamDownloadStatus(download: download)
                            Button("Cancel download", role: .destructive) { confirmCancel = true }
                            if case .failed = download.state {
                                Text("Downloaded parts are kept. Resume verifies their checksums and downloads missing or damaged blocks again.")
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    } else if item.installed == nil, steam.fixedInstallLibrary(appID) != nil {
                        Section("Download") {
                            Button("Cancel unfinished download", role: .destructive) { confirmCancel = true }
                        }
                    }
                    installLocationSection
                    Section {
                        Link(destination: URL(string: "https://store.steampowered.com/app/\(appID)/")!) {
                            Label("View in the Steam Store", systemImage: "safari")
                        }
                    }
                } else {
                    ContentUnavailableView("Game unavailable", systemImage: "questionmark.square.dashed",
                                           description: Text("Refresh your Steam library and try again."))
                }
            }
            .navigationTitle("Steam").navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } } }
            .steamCompatibilityAlert($compatibilityPrompt)
            .task(id: steam.downloads[appID]?.state) { updateStorageDetails() }
            .onChange(of: installLocation) { _, _ in updateStorageDetails() }
            .onChange(of: storage.statuses) { _, _ in updateStorageDetails() }
            .onAppear { storage.start(); storage.refresh() }
            .confirmationDialog("Cancel this download? Downloaded files are deleted.", isPresented: $confirmCancel, titleVisibility: .visible) {
                Button("Cancel download", role: .destructive) {
                    steam.cancelInstall(appID, installed: games.games.contains { $0.id == appID })
                }
                Button("Keep downloading", role: .cancel) {}
            }
        }
    }

    private var installLocationSection: some View {
        Section("Install location") {
            if steam.fixedInstallLibrary(appID) == nil {
                Picker("This download", selection: Binding(get: { selectedLibrary ?? "" }, set: { selectedLibrary = $0.isEmpty ? nil : $0 })) {
                    Text("Use default (\(locationName(storage.downloadLibrary)))").tag("")
                    Text("Internal storage").tag(SteamInstallPaths.libraryRelative)
                    ForEach(storage.records) { record in
                        Text(record.name + (storage.statuses[record.id]?.ready == true ? "" : " (unavailable)"))
                            .tag(record.relativeRoot + "/steamapps")
                            .disabled(storage.statuses[record.id]?.ready != true)
                    }
                    if let selectedLibrary, selectedLibrary != SteamInstallPaths.libraryRelative,
                       !storage.records.contains(where: { $0.relativeRoot + "/steamapps" == selectedLibrary }) {
                        Text("Unavailable location").tag(selectedLibrary).disabled(true)
                    }
                }.pickerStyle(.navigationLink)
                Text("Applies only to this download. Your global default stays unchanged.")
                    .font(.caption).foregroundStyle(.secondary)
            } else {
                LabeledContent("This download", value: locationName(installLocation))
                Text("Updates and unfinished downloads keep their original location.")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if let problem = DrivePaths.shared.problem(installLocation) {
                Text(problem).font(.caption).foregroundStyle(.orange)
            }
            if let freeSpace { LabeledContent("Free at install location", value: formatBytes(freeSpace)) }
            Text("Manage external folders and the global download default in Settings › Storage › External storage.")
                .font(.caption).foregroundStyle(.secondary)
            Text(SteamGameSheet.downloadNote).font(.footnote).foregroundStyle(.secondary)
        }
    }

    private func locationName(_ library: String) -> String {
        guard let id = DrivePaths.mountID(library) else { return "Internal storage" }
        return storage.records.first(where: { $0.id == id })?.name ?? "Unavailable external folder"
    }

    private func updateStorageDetails() {
        partial = steam.hasPartialDownload(appID, selecting: selectedLibrary)
        freeSpace = steam.installFreeBytes(appID, selecting: selectedLibrary)
    }

    static let downloadNote = "Games download directly from Steam with your account into the selected install location. You can leave Madeira while it downloads: on iOS 26 and later iOS shows the download's progress and keeps it going; on earlier versions it pauses after a short while and continues when you return. A download pauses while a game is running and continues afterwards."

    @ViewBuilder private func primaryAction(_ item: SteamGamesRules.Item) -> some View {
        if let installed = item.installed {
            // The download finished (or Steam's client installed the game): its Game details page.
            Button {
                let entry = LibraryModel.shared.steamEntry(installed, title: item.name)
                dismiss(); open(entry)
            } label: {
                HStack(spacing: 10) { Image(systemName: "play.fill"); Text("Open").fontWeight(.semibold) }.frame(minWidth: 100, minHeight: 30)
            }.buttonStyle(.borderedProminent)
        } else if let download = steam.downloads[appID] {
            switch download.state {
            case .active, .queued:
                Button { steam.pause(appID) } label: { steamActionLabel("Pause", symbol: "pause.fill") }
                    .buttonStyle(.bordered)
            case .paused:
                Button { requestDownload() } label: { steamActionLabel("Resume", symbol: "arrow.down.circle.fill") }
                    .buttonStyle(.borderedProminent).disabled(!steam.signedIn || !locationAvailable || download.isChecking)
            case .failed:
                Button { requestDownload() } label: { steamActionLabel("Try again", symbol: "arrow.clockwise") }
                    .buttonStyle(.borderedProminent).disabled(!steam.signedIn || !locationAvailable || download.isChecking)
            }
        } else if item.owned != nil {
            Button { requestDownload() } label: {
                steamActionLabel(partial ? "Resume download" : "Install", symbol: "arrow.down.circle.fill")
            }.buttonStyle(.borderedProminent).disabled(!steam.signedIn || !locationAvailable)
        }
    }

    private func requestDownload() {
        let library = installLocation
        let proceed = { steam.install(appID, library: library) }
        if let prompt = SteamCompatibilityPrompt(appID: appID, action: .download, proceed: proceed) {
            compatibilityPrompt = prompt
        } else {
            proceed()
        }
    }
}

/// Explicit glyph and title: a Label inside a bordered button in a Form row
/// renders title-only, so the icon is drawn directly.
func steamActionLabel(_ title: String, symbol: String) -> some View {
    HStack(spacing: 8) {
        Image(systemName: symbol)
        Text(title).fontWeight(.semibold)
    }.frame(minWidth: 100, minHeight: 30)
}

// MARK: - Game details: Steam Cloud

/// The Steam Cloud section of a Steam game's Game details page: how the
/// account's cloud saves compare with the saves in the prefix, and the
/// download of cloud saves. A save that differs on the two sides is never
/// replaced without the user choosing it here (docs/STEAM_CLOUD.md).
/// The session menu's "Upload saves and close Madeira" (SteamOwnedLibrary.uploadForQuit).
/// One selected game's launch sync. It stays open for retries and conflicts;
/// the launch continues only after the sheet has finished dismissing.
struct SteamCloudLaunchSheet: View {
    let retry: () -> Void
    let skip: () -> Void
    let cancel: () -> Void
    let choose: () -> Void
    @ObservedObject private var library = LibraryModel.shared
    @ObservedObject private var steam = SteamOwnedLibrary.shared

    var body: some View {
        VStack(spacing: 20) {
            if let notice = library.cloudNotice {
                ScrollView {
                    VStack(alignment: .leading, spacing: 16) {
                        Text(notice.title).font(.title2.bold())
                        Text(notice.name).font(.headline)
                        Text(notice.message).foregroundStyle(.secondary)
                        if notice.kind == .syncing {
                            switch steam.cloud[notice.appID]?.phase {
                            case .downloading(let done, let total):
                                ProgressView(value: Double(done), total: Double(max(total, 1))) {
                                    Text("Downloading \(done) of \(total)")
                                }
                            case .uploading(let done, let total):
                                ProgressView(value: Double(done), total: Double(max(total, 1))) {
                                    Text("Uploading \(done) of \(total)")
                                }
                            default:
                                HStack { ProgressView(); Text("Checking saves…") }
                            }
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }
                VStack(spacing: 12) {
                    if notice.kind == .syncing {
                        Button("Skip", action: skip).buttonStyle(.borderedProminent)
                    } else {
                        Button("Retry", action: retry).buttonStyle(.borderedProminent)
                        Button("Launch Anyway", action: skip).buttonStyle(.bordered)
                        if notice.kind == .conflict {
                            Button("Choose which saves to keep", action: choose)
                        }
                    }
                    Button("Cancel", role: .cancel, action: cancel)
                }
            }
        }
        .padding(24)
        .presentationDetents([.medium, .large])
        .interactiveDismissDisabled()
    }
}

struct SteamCloudQuitRow: View {
    let appID: Int
    @ObservedObject private var steam = SteamOwnedLibrary.shared
    @State private var confirmReplace = false

    private var working: Bool { if case .working = steam.cloudQuit { return true }; if case .done = steam.cloudQuit { return true }; return false }
    private var succeeded: Bool { if case .done = steam.cloudQuit { return true }; return false }
    private var savedLocally: Bool { if case .failed = steam.cloudQuit { return true }; return false }
    private var actionColor: Color {
        if succeeded { return .green }
        if savedLocally { return .orange }
        return Color.primary.opacity(0.08)
    }

    private func run(replaceCloud: Bool) {
        Task {
            await steam.uploadForQuit(appID, replaceCloud: replaceCloud)
            switch steam.cloudQuit {
            case .done(let count):
                LogStore.shared.log("[steam-cloud] app=\(appID) quit-upload done files=\(count): closing Madeira")
            case .failed:
                // Uploads never change the device's saves. Every online Play
                // compares them again through the existing launch-sync flow.
                LogStore.shared.log("[steam-cloud] app=\(appID) quit-upload deferred to next online launch: closing Madeira")
            default:
                return      // Conflicts still require the user's choice.
            }
            try? await Task.sleep(nanoseconds: 2_500_000_000)   // leave time to read the result before closing
            exit(0)
        }
    }

    var body: some View {
        if SteamOwnedLibrary.cloudQuitEnabled, steam.signedIn {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 12) {
                    Button { run(replaceCloud: false) } label: {
                        VStack(spacing: 12) {
                            Group {
                                if case .working = steam.cloudQuit {
                                    ProgressView().tint(.primary)
                                } else {
                                    Image(systemName: succeeded ? "checkmark.circle.fill" : (savedLocally ? "internaldrive.fill" : "icloud.and.arrow.up"))
                                        .font(.system(size: 28, weight: .medium))
                                }
                            }.frame(height: 32)
                            Text(succeeded ? "Saves uploaded" : (savedLocally ? "Saved locally" : "Upload saves and close Madeira"))
                                .font(.subheadline.weight(.semibold))
                                .multilineTextAlignment(.center)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        .padding(12)
                        .frame(width: 144, height: 144)
                        .foregroundStyle(succeeded || savedLocally ? Color.white : Color.primary)
                        .background(actionColor, in: RoundedRectangle(cornerRadius: 16))
                    }
                    .buttonStyle(.plain)
                    .disabled(working || savedLocally)
                    .accessibilityLabel("Upload saves and close Madeira")
                    Spacer(minLength: 0)
                }
                switch steam.cloudQuit {
                case .working(let text):
                    Text(text).font(.callout).foregroundStyle(.secondary)
                case .done(let count):
                    Label(count == 0 ? "Steam Cloud is already up to date. Closing…" : "Uploaded \(count) save\(count == 1 ? "" : "s"). Closing…",
                          systemImage: "checkmark.circle.fill").font(.callout).foregroundStyle(.green)
                case .failed(let message):
                    Label("Saves kept locally. They will sync on this game's next online launch. Closing…",
                          systemImage: "internaldrive.fill").font(.callout).foregroundStyle(.orange)
                    Text("Upload failed: \(message)").font(.caption).foregroundStyle(.secondary)
                case .conflict(let count):
                    Text("Not uploaded: \(count) save\(count == 1 ? " was" : "s were") also changed in Steam Cloud, by another device or with no record of a sync here. Uploading would replace the cloud's \(count == 1 ? "copy" : "copies").")
                        .font(.callout).foregroundStyle(.orange)
                    Button("Replace the Steam Cloud saves and close", role: .destructive) { confirmReplace = true }
                        .confirmationDialog("Replace the Steam Cloud saves with this device's?", isPresented: $confirmReplace, titleVisibility: .visible) {
                            Button("Replace the cloud saves", role: .destructive) { run(replaceCloud: true) }
                            Button("Cancel", role: .cancel) { }
                        } message: { Text("The saves in Steam Cloud are overwritten for every device. Their current copies are saved first, in Files › Madeira › Steam Cloud Backups.") }
                case nil:
                    EmptyView()
                }
                Text("Save in the game first. Uploads this game's saves to Steam Cloud, then closes Madeira. If upload fails, local saves are kept for the next online launch. Steam in this session is signed out when the upload starts.")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
    }
}

/// Whether Steam Cloud saves sync: Settings › Steam Cloud saves, kept in madeira.cfg as
/// env.MADEIRA_STEAM_CLOUD (on unless it is 0; docs/STEAM_CLOUD.md). Turning it back on
/// syncs the installed games at once.
@MainActor final class SteamCloudSetting: ObservableObject {
    static let shared = SteamCloudSetting()
    @Published var on = SteamSignIn.flag("MADEIRA_STEAM_CLOUD", default: true) {
        didSet {
            guard on != oldValue else { return }
            MadeiraConfig.set("env.MADEIRA_STEAM_CLOUD", on ? nil : "0")
            SteamLog.event("[steam-cloud] setting on=\(on ? 1 : 0)")
            if on { SteamOwnedLibrary.shared.cloudTurnedOn() } else { SteamOwnedLibrary.shared.objectWillChange.send() }
        }
    }
}

struct SteamCloudSection: View {
    let appID: Int
    @ObservedObject private var steam = SteamOwnedLibrary.shared
    @State private var confirmCloud = false
    @State private var confirmDevice = false

    private static func when(_ seconds: UInt64) -> String {
        seconds == 0 ? "unknown date" : Date(timeIntervalSince1970: TimeInterval(seconds)).formatted(date: .abbreviated, time: .shortened)
    }
    private static func size(_ bytes: UInt64) -> String {
        ByteCountFormatter.string(fromByteCount: Int64(min(bytes, UInt64(Int64.max))), countStyle: .file)
    }
    private static func saves(_ count: Int) -> String { "\(count) save\(count == 1 ? "" : "s")" }

    var body: some View {
        if SteamOwnedLibrary.cloudEnabled {
            Section {
                rows
            } header: {
                Text("Steam Cloud")
            } footer: {
                Text("Saves sync with Steam Cloud before this game starts and when this page first checks them, not while you play. You can skip the launch sync. Use Upload saves and close Madeira in the game menu when you stop, or sync later from this page, Settings, or the next time you start this game. A save that differs on both sides, or that is missing on this device, is never replaced without asking, and a save a sync replaces is kept in Files › Madeira › Steam Cloud Backups.")
            }
        }
    }

    @ViewBuilder private var rows: some View {
        let state = steam.cloud[appID]
        if !steam.signedIn {
            Text("Sign in to Steam to use Steam Cloud.").foregroundStyle(.secondary)
        } else if let state {
            switch state.phase {
            case .checking:
                HStack(spacing: 10) { ProgressView(); Text("Checking Steam Cloud…").foregroundStyle(.secondary) }
            case .downloading(let done, let total):
                ProgressView(value: Double(done), total: Double(max(total, 1))) { Text("Downloading \(done) of \(total)") }
            case .uploading(let done, let total):
                ProgressView(value: Double(done), total: Double(max(total, 1))) { Text("Uploading \(done) of \(total)") }
            case .failed(let message):
                Text(message).font(.callout).foregroundStyle(.orange)
                Button("Try again") { Task { await steam.syncCloud(appID) } }
            case .ready:
                ready(state)
            }
        } else {
            Text("Not synced yet.").foregroundStyle(.secondary)
                .task { await steam.syncCloud(appID) }
            Button("Sync now") { Task { await steam.syncCloud(appID) } }
        }
    }

    @ViewBuilder private func ready(_ state: SteamCloudState) -> some View {
        let audit = state.audit
        let conflicts = state.conflicts
        let same = audit.count(.same)
        if audit.entries.isEmpty {
            Text("No saves in Steam Cloud or on this device for this game.").foregroundStyle(.secondary)
        }
        if !conflicts.isEmpty {
            let missing = conflicts.filter { $0.kind == .cloudOnly }.count
            Label(missing == conflicts.count ? "\(Self.saves(missing)) synced here before \(missing == 1 ? "is" : "are") missing on this device"
                  : "\(Self.saves(conflicts.count)) differ between Steam Cloud and this device", systemImage: "exclamationmark.triangle.fill")
                .foregroundStyle(.orange)
            ForEach(conflicts) { entry in
                VStack(alignment: .leading, spacing: 3) {
                    Text(entry.name).font(.subheadline.weight(.medium))
                    Text("Steam Cloud: \(Self.when(entry.cloudTime)) · \(Self.size(entry.cloudSize))\(entry.kind != .cloudOnly && entry.cloudTime > entry.localTime ? " · newer" : "")")
                        .font(.caption).foregroundStyle(.secondary)
                    Text(entry.kind == .cloudOnly ? "This device: missing (it was synced here before)"
                         : "This device: \(Self.when(entry.localTime)) · \(Self.size(entry.localSize))\(entry.localTime > entry.cloudTime ? " · newer" : "")")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
            Text("Nothing is changed until you choose which to keep.")
                .font(.caption).foregroundStyle(.secondary)
            Button("Keep the Steam Cloud saves…") { confirmCloud = true }
                .confirmationDialog("Use the Steam Cloud version of \(Self.saves(conflicts.count)) on this device? This device's copies are saved first, in Files › Madeira › Steam Cloud Backups.",
                                    isPresented: $confirmCloud, titleVisibility: .visible) {
                    Button("Use the Steam Cloud saves", role: .destructive) { Task { await steam.resolveCloud(appID, useCloud: true) } }
                    Button("Cancel", role: .cancel) {}
                }
            Button("Keep this device's saves…") { confirmDevice = true }
                .confirmationDialog("Keep this device's version of \(Self.saves(conflicts.count))? Saves that differ replace Steam Cloud's for every device; the cloud's copies are saved first, in Files › Madeira › Steam Cloud Backups. Saves missing on this device stay missing, and Steam Cloud keeps them.",
                                    isPresented: $confirmDevice, titleVisibility: .visible) {
                    Button("Keep this device's saves", role: .destructive) { Task { await steam.resolveCloud(appID, useCloud: false) } }
                    Button("Cancel", role: .cancel) {}
                }
        } else if !audit.entries.isEmpty {
            let waiting = audit.count(.differ) + audit.count(.cloudOnly) + audit.count(.localOnly)
            if waiting == 0 {
                Label("In sync", systemImage: "checkmark.icloud").foregroundStyle(.secondary)
            } else {
                // One-sided leftovers: a file deleted on one side, or automatic sync turned off.
                LabeledContent("Not synced", value: Self.saves(waiting))
            }
        }
        if same > 0 { LabeledContent("Same on both", value: "\(same)") }
        if let problem = state.problem {
            Text(problem).font(.callout).foregroundStyle(.orange)
        }
        if let last = state.lastDownload, last.files > 0 {
            Text("Downloaded \(Self.saves(last.files))."
                 + (last.backedUp > 0 ? " \(Self.saves(last.backedUp)) replaced on this device \(last.backedUp == 1 ? "was" : "were") backed up." : ""))
                .font(.caption).foregroundStyle(.secondary)
        }
        if let last = state.lastUpload, last > 0 {
            Text("Uploaded \(Self.saves(last)).").font(.caption).foregroundStyle(.secondary)
        }
        Button("Sync now") { Task { await steam.syncCloud(appID) } }
    }
}

// MARK: - Game details: the Steam section

/// The Steam section of a Steam game's Game details page (LibraryDetail): how
/// the game starts (Madeira Dock, the default, with its per-launch pool choice and
/// one-time installs; or The game, its own program without Steam, SteamDirectStart),
/// its update, a repair of its files and Uninstall.
struct SteamEntrySection: View {
    @Binding var entry: LibraryEntry
    /// The game was uninstalled: the page closes without saving.
    var uninstalled: () -> Void
    @ObservedObject private var dock = MadeiraDockModel.shared
    @ObservedObject private var steam = SteamOwnedLibrary.shared
    @ObservedObject private var games = SteamGamesModel.shared
    @State private var confirmUninstall = false
    @State private var compatibilityPrompt: SteamCompatibilityPrompt?
    @State private var freeSpace: Int64?
    /// "The game": the install folder's programs (the Program picker) and whether
    /// Steam's launch configuration is being read.
    @State private var programs: [String] = []
    @State private var resolving = false

    var body: some View {
        let appID = entry.steamAppID ?? 0
        let installed = games.games.first { $0.id == appID }
        let download = steam.downloads[appID]
        // Madeira manages (updates, repairs, removes) only what it downloaded into Dock's own library folder.
        let managed = installed.map { SteamInstallPaths.isManaged(library: $0.library) } ?? false
        let downloads = SteamOwnedLibrary.enabled && managed
        let direct = entry.startsSteamGameDirectly
        Section {
            Picker("Start with", selection: Binding(get: { direct ? SteamDirectStart.mode : "dock" }, set: { choose($0) })) {
                Text("Madeira Dock").tag("dock")
                Text("The game").tag(SteamDirectStart.mode)
            }
            if direct {
                // The game's own program, from Steam's launch configuration or chosen here.
                if resolving && entry.steamProgram == nil {
                    LabeledContent("Program") { ProgressView() }
                } else if programs.isEmpty && entry.steamProgram == nil {
                    Text("No Windows program was found in this game's install folder.")
                        .font(.caption).foregroundStyle(.orange)
                } else {
                    Picker("Program", selection: Binding(get: { entry.steamProgram ?? "" }, set: { pick($0) })) {
                        if entry.steamProgram == nil { Text("Choose…").tag("") }
                        ForEach(pickerPrograms, id: \.self) { Text($0).tag($0) }
                    }.pickerStyle(.navigationLink)
                    if entry.steamProgramSource == "steam" {
                        if (entry.steamProgramArguments ?? "").isEmpty {
                            Text("From Steam's launch configuration for this game.").font(.caption).foregroundStyle(.secondary)
                        } else {
                            Text("From Steam's launch configuration for this game, with its arguments.").font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }
            } else {
                if !dock.clientInstalled {
                    Text("Madeira Dock needs Valve's client components. Download them in Settings › Steam › Madeira Dock.")
                        .font(.caption).foregroundStyle(.orange)
                }
                Toggle("Launch offline", isOn: Binding(get: { entry.steamOffline == true },
                                                      set: { entry.steamOffline = $0 ? true : nil }))
                    .disabled(!DockOffline.enabled && entry.steamOffline != true)
                if !DockOffline.enabled {
                    Text("Offline launch is disabled by MADEIRA_DOCK_OFFLINE_LOGON. Remove that override to use it.")
                        .font(.caption).foregroundStyle(.orange)
                } else {
                    Text("Saved for this game. Uses Steam's cached sign-in and licences, without online launch checks or Steam Cloud sync. This device's saves may be older. Start online first to prepare offline play. Off keeps automatic network detection. This does not disable networking inside the game.")
                        .font(.caption).foregroundStyle(.secondary)
                }
                Toggle("Smaller JIT pool (512 MB) for this launch", isOn: $dock.compactPool)
                // The game's One-time installs choice (Madeira Dock, DockInstallers).
                if DockInstallers.choiceEnabled, dock.installPrograms[appID] != nil {
                    Picker("One-time installs", selection: Binding(get: { dock.installChoice[appID] ?? .automatic },
                                                                   set: { dock.setInstallChoice(appID, $0) })) {
                        Text("Automatic (game scripts)").tag(DockInstallChoice.automatic)
                        Text("Run at next start").tag(DockInstallChoice.run)
                        Text("Skip").tag(DockInstallChoice.skip)
                    }.pickerStyle(.menu)
                    DockInstallRequestRows(dock: dock, appID: appID, name: entry.title)
                }
            }
            if let download {
                SteamDownloadStatus(download: download)
                switch download.state {
                case .active, .queued: Button("Pause update") { steam.pause(appID) }
                case .paused, .failed:
                    Button("Resume update") { requestDownload(appID) }
                        .disabled(!steam.signedIn || download.isChecking)
                }
            } else if downloads, steam.updateAvailable(appID: appID, installedBuild: games.builds[appID]) {
                Button { requestDownload(appID) } label: { Label("Update available — download", systemImage: "arrow.down.circle") }
                    .disabled(!steam.signedIn)
                if steam.previewingUpdate.contains(appID) {
                    HStack(spacing: 8) {
                        ProgressView()
                        Text("Calculating update size…").font(.caption).foregroundStyle(.secondary)
                    }
                } else if let plan = steam.updateStatuses[appID]?.deltaPlan {
                    updateSummary(plan)
                } else if let previewError = steam.updatePreviewErrors[appID] {
                    Text("Could not estimate update size: \(previewError)")
                        .font(.caption).foregroundStyle(.orange)
                }
            }
            if downloads, download == nil {
                Button {
                    Task {
                        await steam.checkForUpdates(appIDs: [appID], interactive: true)
                        if steam.updateAvailable(appID: appID, installedBuild: games.builds[appID]) {
                            await steam.previewUpdate(appID)
                        }
                    }
                } label: {
                    HStack {
                        Label("Check for updates", systemImage: "arrow.clockwise")
                        if steam.checkingUpdates { Spacer(); ProgressView() }
                    }
                }
                .disabled(!steam.canCheckForUpdates)
                if let checked = steam.updateStatuses[appID] {
                    Text(checked.hasUpdate
                         ? "Update detected (\(checked.changedDepots.count) depot\(checked.changedDepots.count == 1 ? "" : "s") changed)."
                         : "Up to date (checked \(checked.checkedAt.formatted(date: .omitted, time: .shortened))).")
                        .font(.caption).foregroundStyle(.secondary)
                } else if let err = steam.updateCheckError {
                    Text(err).font(.caption).foregroundStyle(.orange)
                }
            }
            if downloads, download == nil {
                Button { requestDownload(appID, repair: true) } label: { Label("Repair installed files", systemImage: "arrow.triangle.2.circlepath") }
                    .disabled(!steam.signedIn)
                Text("Checks installed content and downloads missing or changed files from the current Steam build.")
                    .font(.caption).foregroundStyle(.secondary)
            }
            LabeledContent("App ID", value: String(appID))
            if let installedBuild = games.builds[appID], installedBuild > 0 {
                if let latest = steam.updateStatuses[appID]?.availableBuild, latest > 0, latest != installedBuild,
                   steam.updateAvailable(appID: appID, installedBuild: installedBuild) {
                    LabeledContent("Build", value: "\(installedBuild) → \(latest)")
                } else {
                    LabeledContent("Build", value: String(installedBuild))
                }
            }
            if let freeSpace { LabeledContent("Free at install location", value: formatBytes(freeSpace)) }
            if let status = dock.status {
                VStack(alignment: .leading, spacing: 4) {
                    Text("Last Dock result").font(.caption).foregroundStyle(.secondary)
                    Text(status).font(.footnote)
                }
            }
            if managed, download == nil {
                Button("Uninstall", role: .destructive) { confirmUninstall = true }
            }
        } header: {
            Text("Steam")
        } footer: {
            if direct {
                Text("The game starts its own program in Wine, without Steam. This suits games that run without Steam (DRM-free); a game that needs Steam or its licence check does not start this way, so choose Madeira Dock for it.")
            } else {
                Text("Madeira Dock starts the game through Valve's own Steam client, without the Steam desktop window. Valve's client signs in with your account and decides whether the game may run.")
            }
        }
        .steamCompatibilityAlert($compatibilityPrompt)
        .onAppear { dock.refresh(); games.refresh() }
        .task(id: download?.state) {
            freeSpace = steam.installFreeBytes(appID)
        }
        .task(id: "\(entry.steamStart ?? "dock") \(installed?.installed == true) \(download == nil)") { await resolveProgram() }
        .task(id: "delta-\(appID)-\(games.builds[appID] ?? 0)-\(steam.updateStatuses[appID]?.availableBuild ?? 0)-\(steam.updateAvailable(appID: appID, installedBuild: games.builds[appID]))") {
            guard downloads, download == nil, steam.signedIn,
                  steam.updateAvailable(appID: appID, installedBuild: games.builds[appID]),
                  steam.updateStatuses[appID]?.deltaPlan == nil else { return }
            await steam.previewUpdate(appID)
        }
        .confirmationDialog("Uninstall \(entry.title)? Its downloaded files are deleted from this device. Saves stored elsewhere are kept.",
                            isPresented: $confirmUninstall, titleVisibility: .visible) {
            Button("Uninstall", role: .destructive) {
                if let installed { steam.uninstall(installed) }
                uninstalled()
            }
        }
    }

    private func updateSummary(_ plan: SteamDeltaPlanSummary) -> some View {
        let pct = Int((plan.reusedFraction * 100).rounded())
        var parts: [String] = []
        if plan.updatedFiles > 0 { parts.append("\(plan.updatedFiles) updated") }
        if plan.addedFiles > 0 { parts.append("\(plan.addedFiles) new") }
        if plan.removedFiles > 0 { parts.append("\(plan.removedFiles) removed") }
        if plan.unchangedDepots > 0 { parts.append("\(plan.unchangedDepots) depot\(plan.unchangedDepots == 1 ? "" : "s") unchanged") }
        return VStack(alignment: .leading, spacing: 4) {
            if plan.exactFromManifest {
                Text("Download \(formatBytes(Int64(clamping: plan.downloadCompressedBytes))) instead of \(formatBytes(Int64(clamping: plan.fullInstallBytes))) (\(pct)% reused)")
                    .font(.caption).foregroundStyle(.secondary)
                if !parts.isEmpty {
                    Text(parts.joined(separator: " · "))
                        .font(.caption2).foregroundStyle(.secondary)
                }
            } else {
                Text("Up to \(formatBytes(Int64(clamping: plan.downloadCompressedBytes))) to download (\(plan.changedDepots) changed depot\(plan.changedDepots == 1 ? "" : "s")\(plan.unchangedDepots > 0 ? ", \(plan.unchangedDepots) unchanged" : "")). Existing files will be verified to reuse matching blocks.")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    private func requestDownload(_ appID: Int, repair: Bool = false) {
        let proceed = {
            if repair { steam.repair(appID) } else { steam.install(appID) }
        }
        if let prompt = SteamCompatibilityPrompt(appID: appID, action: .download, proceed: proceed) {
            compatibilityPrompt = prompt
        } else {
            proceed()
        }
    }

    /// The Program picker's rows: the folder's programs, and a kept choice that is not among them.
    private var pickerPrograms: [String] {
        guard let chosen = entry.steamProgram, !programs.contains(chosen) else { return programs }
        return [chosen] + programs
    }

    /// Start with: Madeira Dock (stored as no choice, the default) or The game.
    private func choose(_ mode: String) {
        let next: String? = mode == SteamDirectStart.mode ? mode : nil
        guard next != entry.steamStart else { return }
        entry.steamStart = next
        LogStore.shared.log("[steam-start] app=\(entry.steamAppID ?? 0) mode=\(next == nil ? "dock" : "game")")
    }

    /// The Program picker's choice; it is kept over Steam's launch configuration.
    private func pick(_ program: String) {
        guard !program.isEmpty, program != entry.steamProgram else { return }
        entry.steamProgram = program
        entry.steamProgramArguments = nil
        entry.steamProgramFolder = nil
        entry.steamProgramSource = "choice"
        LogStore.shared.log("[steam-start] app=\(entry.steamAppID ?? 0) program=choice")
    }

    /// "The game": lists the install folder's programs and, unless the user picked one that
    /// is still there, takes Steam's launch configuration for the app (SteamDirectStart.choose);
    /// failing that, the only program when there is exactly one.
    private func resolveProgram() async {
        guard DrivePaths.shared.problem(entry.relativePath) == nil, entry.startsSteamGameDirectly, let appID = entry.steamAppID else { return }
        let folder = LibraryModel.drive.appendingPathComponent(entry.relativePath, isDirectory: true)
        let found = await Task.detached(priority: .userInitiated) { SteamDirectStart.programs(in: folder) }.value
        programs = found
        if entry.steamProgramSource == "choice", let program = entry.steamProgram, found.contains(program) { return }
        resolving = true
        let options = await steam.launchOptions(appID: appID) ?? []
        resolving = false
        guard DrivePaths.shared.problem(entry.relativePath) == nil, entry.startsSteamGameDirectly, entry.steamAppID == appID else { return }
        let choice = await Task.detached(priority: .userInitiated) { SteamDirectStart.choose(options, installFolder: folder) }.value
        if let choice {
            entry.steamProgram = choice.program
            entry.steamProgramArguments = choice.arguments.isEmpty ? nil : choice.arguments
            entry.steamProgramFolder = choice.folder
            entry.steamProgramSource = "steam"
        } else if let program = entry.steamProgram, found.contains(program) {
            // Kept: an earlier choice that is still installed.
        } else if found.count == 1 {
            entry.steamProgram = found[0]
            entry.steamProgramArguments = nil; entry.steamProgramFolder = nil
            entry.steamProgramSource = "only"
        } else {
            entry.steamProgram = nil
            entry.steamProgramArguments = nil; entry.steamProgramFolder = nil
            entry.steamProgramSource = nil
        }
        LogStore.shared.log("[steam-start] app=\(appID) launch-entries=\(options.count) programs=\(found.count) source=\(entry.steamProgramSource ?? "none")")
    }
}
