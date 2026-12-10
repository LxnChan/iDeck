//
//  LibraryBCD.swift
//  Madeira
//
//  madeira-bcd: this fork's per-game options inside upstream's library.
//
//  A game's madeira-bcd options are keyed by its Windows path: the switches in
//  LibraryPrefs (AVX, Wine's C++ runtime, NVIDIA) and the game's own config
//  file (GameProfiles.swift: any madeira.cfg key or env.NAME line).
//

import Foundation

/// Recognize a compiled allocator requirement before the shared Wine task starts.
/// This does not modify the executable or change its allocation contract.
enum GuestAddressSpace {
    static func reservationMiB(in data: Data) -> Int? {
        func u16(_ offset: Int) -> Int {
            guard offset >= 0, offset <= data.count - 2 else { return 0 }
            return Int(data[offset]) | Int(data[offset + 1]) << 8
        }
        func u32(_ offset: Int) -> Int {
            guard offset >= 0, offset <= data.count - 4 else { return 0 }
            return (0..<4).reduce(0) { $0 | Int(data[offset + $1]) << ($1 * 8) }
        }
        guard data.count >= 64, u16(0) == 0x5a4d else { return nil }
        let pe = u32(60)
        guard pe >= 64, pe <= data.count - 264, u32(pe) == 0x4550,
              u16(pe + 4) == 0x8664, u16(pe + 24) == 0x20b,
              data.range(of: Data("MallocBinned3.cpp\0".utf8)) != nil,
              data.range(of: Data("Binned3\0".utf16.flatMap { [UInt8($0 & 255), UInt8($0 >> 8)] })) != nil else { return nil }
        let sections = pe + 24 + u16(pe + 20)
        guard (1...96).contains(u16(pe + 6)), sections <= data.count - u16(pe + 6) * 40 else { return nil }
        for index in 0..<u16(pe + 6) {
            let section = sections + index * 40
            let size = u32(section + 16), start = u32(section + 20)
            guard u32(section + 36) & 0x20000000 != 0,
                  size >= 128, start <= data.count - size else { continue }
            // Binned3's constructor rounds 0x7fffffff down to 1 GiB, then
            // multiplies it by 48 pools. Match both operations in executable
            // code, alongside the engine's allocator markers.
            var search = start..<(start + size)
            while let constant = data.range(of: Data([0x41, 0xbc, 0xff, 0xff, 0xff, 0x7f]), in: search) {
                let nearby = constant.upperBound..<min(constant.upperBound + 128, start + size)
                if data.range(of: Data([0x49, 0x0f, 0xbd, 0xcc]), in: nearby) != nil,
                   data.range(of: Data([0x48, 0x8d, 0x14, 0x40, 0x48, 0xc1, 0xe2, 0x04]), in: nearby) != nil {
                    return 48 * 1024
                }
                search = constant.upperBound..<(start + size)
            }
        }
        return nil
    }

    static func reservationMiB(at url: URL) -> Int? {
        func inspect(_ executable: URL) -> Int? {
            guard let bytes = try? executable.resourceValues(forKeys: [.fileSizeKey]).fileSize,
                  bytes > 0, bytes <= 512 * 1024 * 1024,
                  let data = try? Data(contentsOf: executable, options: .mappedIfSafe) else { return nil }
            return reservationMiB(in: data)
        }
        var directory: ObjCBool = false
        guard FileManager.default.fileExists(atPath: url.path, isDirectory: &directory) else { return nil }
        if !directory.boolValue, let requirement = inspect(url) { return requirement }
        // Steam can select the bootstrap executable or the install folder.
        // Check the engine's normal Binaries/Win64 children as well, without
        // walking content archives, plugins, or unrelated executables.
        let root = directory.boolValue ? url : url.deletingLastPathComponent()
        guard let files = FileManager.default.enumerator(at: root, includingPropertiesForKeys: [.isDirectoryKey],
                                                        options: [.skipsHiddenFiles]) else { return nil }
        var inspected = 0
        for case let candidate as URL in files {
            let parts = candidate.pathComponents.dropFirst(root.pathComponents.count)
            if parts.count > 4 || ["Content", "Engine"].contains(candidate.lastPathComponent) {
                files.skipDescendants()
                continue
            }
            guard candidate.pathExtension.lowercased() == "exe",
                  candidate.deletingLastPathComponent().lastPathComponent == "Win64",
                  candidate.deletingLastPathComponent().deletingLastPathComponent().lastPathComponent == "Binaries" else { continue }
            inspected += 1
            if let requirement = inspect(candidate) { return requirement }
            if inspected >= 16 { break }
        }
        return nil
    }

    @discardableResult static func configure(_ url: URL?) -> Int? {
        unsetenv("WINE_IOS_GUEST_RESERVE_MB")
        guard let url, let requirement = reservationMiB(at: url) else { return nil }
        setenv("WINE_IOS_GUEST_RESERVE_MB", String(requirement), 1)
        return requirement
    }
}

/// What a launch exports on top of the exe, its arguments and its screen.
enum BCDLaunch {
    /// Direct game starts need the same rule as games created later by Steam.
    /// The actual initial executable keeps desktop/services routes from adding twice.
    static func appendInitialArguments(_ entry: LibraryEntry, initialProgramIsChild: Bool = false) throws {
        // Runtime preparation starts the original program as a child. Its
        // normal child-launch path will apply this same rule exactly once.
        guard !initialProgramIsChild, entry.desktop != true,
              let rule = ChildLaunchArguments(configuration: GameProfile(windowsPath: entry.windowsPath).text),
              let executable = getenv("MADEIRA_EXE"), let arguments = getenv("MADEIRA_ARGS") else { return }
        let original = String(cString: arguments)
        let combined = try rule.appending(to: original, executable: String(cString: executable))
        if combined != original { setenv("MADEIRA_ARGS", combined, 1) }
    }

    /// The switches every launch of a game applies. Everything is set or unset, so a
    /// previous launch's choice never leaks into this one.
    static func applyExtras(avx: Bool, wineVCRT: Bool, nvidia: Bool,
                            nvidiaModel: NvidiaGPUModel = .defaultModel, profile: GameProfile?) {
        if avx { setenv("MADEIRA_FEX_AVX", "1", 1) } else { unsetenv("MADEIRA_FEX_AVX") }
        if wineVCRT { setenv("MADEIRA_WINE_VCRT", "1", 1) } else { unsetenv("MADEIRA_WINE_VCRT") }
        var dxmtExtra: [String] = []
        if nvidia {
            setenv("DXMT_ENABLE_NVEXT", "1", 1)
            setenv("MADEIRA_NVIDIA_DEVICE_ID", nvidiaModel.rawValue, 1)
            // win32u registers the same selected NVIDIA PCI device as the
            // display adapter; ContentView merges this id into DXMT_CONFIG.
            dxmtExtra.append("dxgi.customDeviceId=\(nvidiaModel.rawValue)")
            // DXGI's output carries user32's monitor handle and user32's mode
            // list, so a game can find its monitor on the adapter. Default-on
            // in this fork until the build 222 switch to upstream, where both
            // became 32-bit-only switches; Ghost of Tsushima has said "No
            // installed graphics card ... monitor connected to it" on every
            // launch since (logs 2026-10-01 16:15 / 16:16 / 17:04; 2026-09-28
            // ran with both). A game file's env.NAME = 0 still wins.
            setenv("DXMT_WSI_MONITOR_IDENTITY", "1", 1)
            setenv("DXMT_WSI_MODE_TABLE", "1", 1)
        } else {
            unsetenv("DXMT_ENABLE_NVEXT")
            unsetenv("MADEIRA_NVIDIA_DEVICE_ID")
            unsetenv("DXMT_WSI_MONITOR_IDENTITY")
            unsetenv("DXMT_WSI_MODE_TABLE")
        }
        // The game's own settings (GameProfiles.swift).
        if let p = profile, p.hasSettings, let u = p.url {
            setenv("MADEIRA_CFG_GAME", u.path, 1)
        } else {
            unsetenv("MADEIRA_CFG_GAME")
        }
        if dxmtExtra.isEmpty { unsetenv("MADEIRA_DXMT_EXTRA") }
        else { setenv("MADEIRA_DXMT_EXTRA", dxmtExtra.joined(separator: ";"), 1)   /* DXMT splits on ";" */ }
    }

    /// A start from upstream's library: this game's madeira-bcd options. The
    /// FPS limit is the entry's (upstream's FPS picker, which offers 40 FPS too).
    static func applyLibrary(_ entry: LibraryEntry) {
        if entry.desktop == true {
            applyExtras(avx: false, wineVCRT: false, nvidia: false, profile: nil)
            return
        }
        let path = entry.windowsPath
        let profile = GameProfile(windowsPath: path)
        applyExtras(avx: LibraryPrefs.avx(path), wineVCRT: LibraryPrefs.wineVCRT(path),
                    nvidia: LibraryPrefs.nvidia(path), nvidiaModel: LibraryPrefs.nvidiaModel(path),
                    profile: profile)
        let program = path.split(separator: "\\").last.map(String.init) ?? path
        LogStore.shared.log("[bcd] library launch \(program): avx=\(LibraryPrefs.avx(path) ? 1 : 0) "
                            + "wine-vcrt=\(LibraryPrefs.wineVCRT(path) ? 1 : 0) nvidia=\(LibraryPrefs.nvidia(path) ? 1 : 0) "
                            + "nvidia-model=\(LibraryPrefs.nvidiaModel(path).rawValue) "
                            + "game-config=\(profile.hasSettings ? 1 : 0)")
    }
}
