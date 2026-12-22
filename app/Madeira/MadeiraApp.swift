import Foundation
import SwiftUI
import UIKit
import AVFoundation
import Combine

enum MicrophoneManager {
    static func requestPermission() {
        if #available(iOS 17.0, *) {
            AVAudioApplication.requestRecordPermission { granted in
                fputs("[audio] microphone permission: \(granted ? "granted" : "denied")\n", stderr)
            }
        } else {
            AVAudioSession.sharedInstance().requestRecordPermission { granted in
                fputs("[audio] microphone permission: \(granted ? "granted" : "denied")\n", stderr)
            }
        }
    }
}

extension Notification.Name {
    static let appMenuAddCustomGame = Notification.Name("appMenuAddCustomGame")
    static let appMenuLaunchDesktop = Notification.Name("appMenuLaunchDesktop")
    static let appMenuLaunchSteamDesktop = Notification.Name("appMenuLaunchSteamDesktop")
    static let appMenuLaunchSteamBigPicture = Notification.Name("appMenuLaunchSteamBigPicture")
    static let appMenuNavigate = Notification.Name("appMenuNavigate")
    static let appMenuEnableJIT = Notification.Name("appMenuEnableJIT")
    static let appMenuToggleSidebar = Notification.Name("appMenuToggleSidebar")
}

// MARK: - Menu policy

enum AppMenuScene: String, CaseIterable {
    case home, settings, desktop, game

    static func resolve(settings: Bool, librarySession: Bool, desktop: Bool, steamSession: Bool) -> Self {
        if steamSession { return .desktop }
        if librarySession { return desktop ? .desktop : .game }
        return settings ? .settings : .home
    }
}

enum AppMenuAction: String, CaseIterable {
    case addGame, launchDesktop, launchSteam, launchBigPicture, closeSession
    case library, settings, allSettings, refresh, enableJIT, sidebar
    case steamSettings, runtimeSettings, networkSettings, displaySettings, storageSettings, diagnosticsSettings, aboutSettings
    case keyboard, pointerLock, touchControls, performance, resume, sessionControls
    case guide, about

    static let categories: [Self] = [.steamSettings, .runtimeSettings, .networkSettings, .displaySettings,
                                      .storageSettings, .diagnosticsSettings, .aboutSettings]
    var destination: String? {
        switch self {
        case .library: return "library"
        case .settings: return "settings"
        case .allSettings: return "allSettings"
        case .steamSettings: return "steam"
        case .runtimeSettings: return "runtime"
        case .networkSettings: return "network"
        case .displaySettings: return "display"
        case .storageSettings: return "storage"
        case .diagnosticsSettings: return "diagnostics"
        case .aboutSettings: return "about"
        default: return nil
        }
    }
    func title(in scene: AppMenuScene) -> String {
        switch self {
        case .addGame: return "Add Custom Game…"
        case .launchDesktop: return "Open Desktop"
        case .launchSteam: return "Open Steam Launcher"
        case .launchBigPicture: return "Open Steam Big Picture"
        case .closeSession: return scene == .desktop ? "Close Desktop Session" : "Close Game"
        case .library: return "Library"
        case .settings: return "Settings"
        case .allSettings: return "Open Configuration…"
        case .refresh: return "Refresh Library"
        case .enableJIT: return "Enable JIT"
        case .sidebar: return "Toggle Sidebar"
        case .steamSettings: return "Steam"
        case .runtimeSettings: return "Runtime"
        case .networkSettings: return "Network Proxy"
        case .displaySettings: return "Pointer & Display"
        case .storageSettings: return "Storage"
        case .diagnosticsSettings: return "Diagnostics"
        case .aboutSettings: return "About"
        case .keyboard: return "Show Keyboard"
        case .pointerLock: return "Lock Pointer"
        case .touchControls: return "Touch Controls"
        case .performance: return "Performance Overlay"
        case .resume: return scene == .desktop ? "Return to Desktop" : "Return to Game"
        case .sessionControls: return scene == .desktop ? "Desktop Controls" : "Game Controls"
        case .guide:
            switch scene {
            case .home: return "Library Help"
            case .settings: return "Settings Help"
            case .desktop: return "Keyboard and Mouse Help"
            case .game: return "Game Controls Help"
            }
        case .about: return "About iDeck"
        }
    }
}

struct AppMenuLayout {
    let file: [AppMenuAction]
    let view: [AppMenuAction]
    let window: [AppMenuAction]
    let help: [AppMenuAction]

    static func forScene(_ scene: AppMenuScene) -> Self {
        switch scene {
        case .home:
            return Self(file: [.addGame, .launchDesktop, .launchSteam, .launchBigPicture],
                        view: [.refresh, .enableJIT], window: [.library, .settings], help: [.guide, .about])
        case .settings:
            return Self(file: [.allSettings], view: [.sidebar] + AppMenuAction.categories,
                        window: [.library, .settings], help: [.guide, .about])
        case .desktop:
            return Self(file: [.closeSession], view: [.keyboard, .pointerLock, .touchControls],
                        window: [.resume, .sessionControls], help: [.guide, .about])
        case .game:
            return Self(file: [.closeSession], view: [.keyboard, .pointerLock, .touchControls, .performance],
                        window: [.resume, .sessionControls], help: [.guide, .about])
        }
    }
    func contains(_ action: AppMenuAction) -> Bool {
        (file + view + window + help).contains(action)
    }
}

// MARK: - Live menu context

@MainActor final class AppMenuContext {
    static let shared = AppMenuContext()
    private(set) var settingsVisible = false
    private(set) var category = "runtime"
    private var pendingDestination: String?
    private var observers: [AnyCancellable] = []
    private var lastSnapshot: Snapshot?
    private struct Snapshot: Equatable {
        let scene: AppMenuScene
        let category: String
        let title: String
        let menu: Bool
        let pointer: Bool
        let mouse: Bool
        let touch: Bool
        let performance: Bool
        let jit: Bool
        let jitBusy: Bool
        let preparing: Bool
        let controlReady: Bool
        let controlBusy: Bool
    }
    var scene: AppMenuScene {
        let library = LibraryModel.shared
        return .resolve(settings: settingsVisible, librarySession: library.current != nil,
                        desktop: library.activeEntry?.desktop == true, steamSession: IDeckState.shared.running)
    }
    func showSettings(_ shown: Bool, category: String? = nil) {
        settingsVisible = shown
        if let category { self.category = category }
        refresh()
    }
    func navigate(to destination: String) {
        pendingDestination = destination
        NotificationCenter.default.post(name: .appMenuNavigate, object: destination)
    }
    func takeDestination() -> String? {
        defer { pendingDestination = nil }
        return pendingDestination
    }
    func start() {
        guard observers.isEmpty else { return }
        let changes = [LibraryModel.shared.objectWillChange, IDeckState.shared.objectWillChange,
                       TouchControlsModel.shared.objectWillChange, HardwareInput.shared.objectWillChange,
                       LibraryJITState.shared.objectWillChange, JITCoordinator.shared.objectWillChange]
        for publisher in changes {
            observers.append(publisher.sink { [weak self] _ in
                // ObservableObject publishes before the changed value is stored.
                DispatchQueue.main.async { self?.refresh() }
            })
        }
        refresh()
    }
    func refresh() {
        let library = LibraryModel.shared, steam = IDeckState.shared
        let title: String
        switch scene {
        case .home: title = "Library"
        case .settings: title = "Settings"
        case .desktop: title = steam.running ? "Steam" : "Desktop"
        case .game: title = library.activeEntry?.title ?? "Game"
        }
        let snapshot = Snapshot(scene: scene, category: category, title: title,
            menu: steam.running ? steam.menu : library.menu, pointer: HardwareInput.shared.pointerLocked,
            mouse: HardwareInput.shared.mouseConnected,
            touch: TouchControlsModel.shared.visible, performance: library.performance,
            jit: StikJITHelper.ready, jitBusy: JITCoordinator.shared.busy, preparing: library.launching || steam.preparing,
            controlReady: steam.controlReady, controlBusy: steam.controlBusy)
        guard snapshot != lastSnapshot else { return }
        lastSnapshot = snapshot
        for case let windowScene as UIWindowScene in UIApplication.shared.connectedScenes
            where windowScene.activationState == .foregroundActive {
            windowScene.title = title
        }
        UIMenuSystem.main.setNeedsRebuild()
    }
    func allows(_ action: AppMenuAction) -> Bool {
        guard AppMenuLayout.forScene(scene).contains(action) else { return false }
        let library = LibraryModel.shared, steam = IDeckState.shared
        switch action {
        case .library, .settings, .allSettings, .refresh, .steamSettings, .runtimeSettings, .networkSettings,
             .displaySettings, .storageSettings, .diagnosticsSettings, .aboutSettings:
            return library.enabled
        case .launchDesktop, .launchSteam, .launchBigPicture, .addGame:
            return library.current == nil && !steam.running && !library.launching && !steam.preparing
        case .enableJIT: return !StikJITHelper.ready && !JITCoordinator.shared.busy
        case .closeSession: return steam.running ? steam.controlReady && !steam.controlBusy : library.current != nil
        case .pointerLock: return HardwareInput.pointerLockAvailable && HardwareInput.shared.mouseConnected
        case .performance: return library.current != nil
        default: return true
        }
    }
}

@MainActor
final class MadeiraAppDelegate: UIResponder, UIApplicationDelegate {
    static var orientationMask: UIInterfaceOrientationMask = .allButUpsideDown

    func application(_ application: UIApplication, supportedInterfaceOrientationsFor window: UIWindow?) -> UIInterfaceOrientationMask {
        Self.orientationMask
    }

    override func buildMenu(with builder: UIMenuBuilder) {
        super.buildMenu(with: builder)
        guard builder.system == .main else { return }
        let layout = AppMenuLayout.forScene(AppMenuContext.shared.scene)
        builder.remove(menu: .format)
        replaceMenu(.file, title: "File", actions: layout.file, builder: builder, after: .application)
        let categories = layout.view.filter { AppMenuAction.categories.contains($0) }
        var viewItems: [UIMenuElement] = layout.view.filter { !AppMenuAction.categories.contains($0) }.map(menuCommand)
        if !categories.isEmpty {
            viewItems.append(UIMenu(title: "Go to Category", children: categories.map(menuCommand)))
        }
        replaceMenu(.view, title: "View", children: viewItems, builder: builder, after: .file)
        // Keep system window management, tiling, and open-window commands.
        let navigation = UIMenu(title: "", identifier: UIMenu.Identifier("ideck.scene-navigation"),
                                options: .displayInline, children: layout.window.map(menuCommand))
        if builder.menu(for: .window) != nil {
            builder.insertChild(navigation, atStartOfMenu: .window)
        } else {
            replaceMenu(.window, title: "Window", children: [navigation], builder: builder, after: .view)
        }
        replaceMenu(.help, title: "Help", actions: layout.help, builder: builder, after: .window)
    }
    private func replaceMenu(_ id: UIMenu.Identifier, title: String, actions: [AppMenuAction],
                             builder: UIMenuBuilder, after previous: UIMenu.Identifier) {
        replaceMenu(id, title: title, children: actions.map(menuCommand), builder: builder, after: previous)
    }
    private func replaceMenu(_ id: UIMenu.Identifier, title: String, children: [UIMenuElement],
                             builder: UIMenuBuilder, after previous: UIMenu.Identifier) {
        let menu = UIMenu(title: title, identifier: id, children: children)
        if builder.menu(for: id) != nil { builder.replace(menu: id, with: menu) }
        else { builder.insertSibling(menu, afterMenu: previous) }
    }
    private func menuCommand(_ action: AppMenuAction) -> UICommand {
        let context = AppMenuContext.shared, steam = IDeckState.shared
        var title = action.title(in: context.scene)
        if steam.running {
            if action == .closeSession { title = "Close Game and Return to Steam" }
            if action == .resume { title = "Return to Steam Session" }
            if action == .sessionControls { title = "Steam Session Controls" }
        }
        var state = UIMenuElement.State.off
        switch action {
        case .library: state = context.scene == .home ? .on : .off
        case .settings: state = context.scene == .settings ? .on : .off
        case .pointerLock:
            state = HardwareInput.shared.pointerLocked ? .on : .off
            title = state == .on ? "Unlock Pointer" : "Lock Pointer"
        case .touchControls: state = TouchControlsModel.shared.visible ? .on : .off
        case .performance: state = LibraryModel.shared.performance ? .on : .off
        case .sessionControls: state = (steam.running ? steam.menu : LibraryModel.shared.menu) ? .on : .off
        default:
            if action.destination == context.category { state = .on }
        }
        let key: String?, modifiers: UIKeyModifierFlags
        switch action {
        case .addGame: key = "n"; modifiers = .command
        case .launchDesktop: key = "1"; modifiers = .command
        case .launchSteam: key = "2"; modifiers = .command
        case .launchBigPicture: key = "3"; modifiers = .command
        case .library: key = "l"; modifiers = .command
        case .settings: key = ","; modifiers = .command
        case .refresh: key = "r"; modifiers = .command
        case .sidebar: key = "s"; modifiers = [.command, .control]
        case .keyboard: key = "k"; modifiers = .command
        case .sessionControls: key = "m"; modifiers = [.command, .shift]
        default: key = nil; modifiers = []
        }
        let command: UICommand
        if let key {
            command = UIKeyCommand(title: title, action: #selector(handleMenuCommand(_:)), input: key,
                                   modifierFlags: modifiers, propertyList: action.rawValue)
        } else {
            command = UICommand(title: title, action: #selector(handleMenuCommand(_:)), propertyList: action.rawValue)
        }
        command.state = state
        command.attributes = context.allows(action) ? [] : .disabled
        return command
    }
    override func canPerformAction(_ action: Selector, withSender sender: Any?) -> Bool {
        if action == #selector(handleMenuCommand(_:)) {
            guard let command = sender as? UICommand, let raw = command.propertyList as? String,
                  let item = AppMenuAction(rawValue: raw) else { return false }
            return AppMenuContext.shared.allows(item)
        }
        return super.canPerformAction(action, withSender: sender)
    }
    @objc private func handleMenuCommand(_ command: UICommand) {
        guard let raw = command.propertyList as? String, let action = AppMenuAction(rawValue: raw),
              AppMenuContext.shared.allows(action) else { return }
        if let destination = action.destination {
            AppMenuContext.shared.navigate(to: destination)
            return
        }
        let library = LibraryModel.shared, steam = IDeckState.shared
        switch action {
        case .addGame: NotificationCenter.default.post(name: .appMenuAddCustomGame, object: nil)
        case .launchDesktop: NotificationCenter.default.post(name: .appMenuLaunchDesktop, object: nil)
        case .launchSteam: NotificationCenter.default.post(name: .appMenuLaunchSteamDesktop, object: nil)
        case .launchBigPicture: NotificationCenter.default.post(name: .appMenuLaunchSteamBigPicture, object: nil)
        case .closeSession:
            if steam.running { steam.command(.exitGame) } else { library.requestQuit() }
        case .refresh: Task { await SteamGamesSection.refresh() }
        case .enableJIT: NotificationCenter.default.post(name: .appMenuEnableJIT, object: nil)
        case .sidebar: NotificationCenter.default.post(name: .appMenuToggleSidebar, object: nil)
        case .keyboard:
            library.menu = false; steam.menu = false
            if library.current != nil { LibraryKeyboard.show() } else { MetalBackedView.toggleKeyboard() }
        case .pointerLock: HardwareInput.shared.togglePointerLock(why: "menu bar")
        case .touchControls:
            TouchControlsModel.shared.visible.toggle()
            if library.current != nil { library.saveCurrentProfile() }
        case .performance:
            library.performance.toggle(); library.saveCurrentProfile()
        case .resume:
            library.menu = false; steam.menu = false
        case .sessionControls:
            LibraryKeyboard.hide()
            if steam.running { steam.menu.toggle() }
            else if library.menu { library.menu = false }
            else { library.showMenu() }
        case .guide:
            let path = AppMenuContext.shared.scene == .desktop ? "KEYBOARD_MOUSE.md" : "LIBRARY.md"
            UIApplication.shared.open(URL(string: "https://github.com/LxnChan/iDeck/blob/main/docs/\(path)")!)
        case .about: showAbout()
        default: break
        }
        AppMenuContext.shared.refresh()
    }
    private func showAbout() {
        let appName = Bundle.main.infoDictionary?["CFBundleDisplayName"] as? String ?? (IDeckState.enabled ? "iDeck" : "Madeira")
        let alert = UIAlertController(title: "\(appName) · \(LibraryBuildIdentity.current)",
            message: "PC gaming and Windows compatibility on iOS and iPadOS, powered by Madeira, Wine, FEX-Emu, and DXMT.\n\nUpstream iDeck was created by Kusch Qin (@kuscholar), building on Madeira by Will Faust and its contributors.",
            preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "OK", style: .default))
        for case let scene as UIWindowScene in UIApplication.shared.connectedScenes where scene.activationState == .foregroundActive {
            guard let root = scene.windows.first(where: { $0.isKeyWindow })?.rootViewController else { continue }
            var top = root
            while let presented = top.presentedViewController { top = presented }
            top.present(alert, animated: true)
            break
        }
    }
}

enum GameSessionOrientation {
    @MainActor private static var locked = false

    static func setLandscapeLocked(_ enabled: Bool) {
        DispatchQueue.main.async { applyLandscapeLock(enabled) }
    }

    @MainActor private static func applyLandscapeLock(_ enabled: Bool) {
        guard UIDevice.current.userInterfaceIdiom == .phone else { return }
        let wasLocked = locked
        locked = enabled
        MadeiraAppDelegate.orientationMask = enabled ? .landscape : .allButUpsideDown
        guard enabled || wasLocked else { return }
        for case let scene as UIWindowScene in UIApplication.shared.connectedScenes where scene.activationState == .foregroundActive {
            for window in scene.windows {
                window.rootViewController?.setNeedsUpdateOfSupportedInterfaceOrientations()
            }
            scene.requestGeometryUpdate(.iOS(interfaceOrientations: enabled ? .landscape : .portrait)) { error in
                LogStore.shared.log("[orientation] rotation request failed: \(error.localizedDescription)")
            }
        }
    }
}

@main
struct MadeiraApp: App {
    @UIApplicationDelegateAdaptor(MadeiraAppDelegate.self) private var appDelegate
    init() {
        // madeira-bcd: the Metal Performance HUD's performance insights (the
        // notes that stack up left of its panel: shader compiles, similar render
        // passes, blit encoders) cover the game. Off unless madeira.cfg says
        // env.MTL_HUD_INSIGHTS_ENABLED = 1, which is exported later and wins.
        setenv("MTL_HUD_INSIGHTS_ENABLED", "0", 0)
        // ml1172: read the screen on the main thread; library entries, whose
        // default Resolution comes from it, are also made on other threads.
        _ = ResolutionChoices.screen
        SteamAuthAPI.configure(
            transportObserver: { _, metrics in SteamNetworkMetrics.log(metrics, kind: "auth") },
            eventLogger: { SteamLog.connection($0) },
            proxyActive: { NetworkProxySettings.shared.isAppActive },
            fallbackCall: { method, body in try await SteamCMAuthTransport.shared.call(method: method, body: body) }
        )
    }

    var body: some Scene {
        WindowGroup {
            ContentView()
                .modifier(ClaimGamepadEvents())
                .onAppear {
                    GamepadInput.shared.start()
                    HardwareInput.shared.start()
                    MicrophoneManager.requestPermission()
                    // Finish any VPN restore owed by an interrupted JIT shortcut before
                    // the launch check is allowed to open LocalDevVPN.
                    JITNetworkShortcut.shared.restoreLeftover {
                        LocalDevVPNLaunchCoordinator.shared.start()
                    }
                    SteamCMDirectoryWarmup.shared.start()
                    ExternalStorage.shared.start()
                }
                // madeira://jit-network/... (the Madeira JIT shortcut returning, JITNetwork.swift),
                // else madeira://play?exe=... (Home Screen shortcuts, SavesAndShortcuts.swift).
                .onOpenURL { url in if !JITNetworkShortcut.shared.handle(url) { ShortcutRouter.shared.handle(url) } }
        }
    }
}
