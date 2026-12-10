// SPDX-License-Identifier: GPL-3.0-or-later
// Madeira Converter Exception: see LICENSE-EXCEPTION.md
// The runner inserts the production navigation containers and header below.
// Runtime and account data are fixtures; no Wine, JIT, or Steam session starts.
import SwiftUI
import UIKit

final class LibraryJITState: ObservableObject {
    static let shared = LibraryJITState()
    @Published var enabled = false
    func refresh() {}
}
final class IDeckState: ObservableObject {
    static let enabled = true
    static let shared = IDeckState()
    @Published var bigPictureMode = false
}
final class ExternalStorage: ObservableObject {
    static let shared = ExternalStorage()
    enum ConnectionIndicator {
        case connected, partial, unavailable
        var label: String { "External drive unavailable" }
    }
    struct Record { let id = 0; let enabled = true }
    struct Status { let ready = false }
    @Published var connectionIndicator: ConnectionIndicator? = .unavailable
    let records = [Record()]
    let statuses: [Int: Status] = [:]
    func refresh() {}
}

// PRODUCTION_TYPES

struct SteamSettingsAccountRow: View {
    var body: some View {
        HStack(spacing: 12) {
            Image(systemName: "person.crop.circle.fill").font(.system(size: 48)).foregroundStyle(.secondary)
            VStack(alignment: .leading) {
                Text("Player").font(.headline)
                Text("Steam account, client, and saves").font(.subheadline).foregroundStyle(.secondary)
            }
        }.padding(.vertical, 12)
    }
}

struct Measure: View {
    let id: String
    var body: some View {
        GeometryReader { geometry in
            Color.clear.onChange(of: geometry.frame(in: .global), initial: true) { _, frame in
                LayoutReport.frames[id] = frame
            }
            .background(NativeMeasure(id: id))
        }
    }
}
private final class MeasuredView: UIView {
    var measurementID = ""
}
private struct NativeMeasure: UIViewRepresentable {
    let id: String
    func makeUIView(context: Context) -> MeasuredView {
        let view = MeasuredView()
        view.isUserInteractionEnabled = false
        return view
    }
    func updateUIView(_ view: MeasuredView, context: Context) { view.measurementID = id }
}
@MainActor enum LayoutReport {
    static var frames: [String: CGRect] = [:]
    static func save() {
        guard let scene = UIApplication.shared.connectedScenes.compactMap({ $0 as? UIWindowScene }).first,
              let window = scene.windows.first(where: \.isKeyWindow) else { return }
        func rect(_ r: CGRect) -> [String: CGFloat] {
            ["x": r.minX, "y": r.minY, "width": r.width, "height": r.height]
        }
        var bars: [[String: CGFloat]] = []
        var buttons: [[String: Any]] = []
        var visibleFrames: [String: CGRect] = [:]
        func walk(_ view: UIView) {
            guard !view.isHidden, view.alpha > 0.01 else { return }
            let frame = view.convert(view.bounds, to: window)
            // Hidden split-view columns can keep publishing SwiftUI coordinates.
            // Prefer markers in the actual visible hierarchy at capture time.
            if let marker = view as? MeasuredView, frame.intersects(window.bounds),
               frame.width > 0, frame.height > 0 {
                visibleFrames[marker.measurementID] = frame
            }
            if let bar = view as? UINavigationBar, !bar.isHidden { bars.append(rect(frame)) }
            if let button = view as? UIButton {
                buttons.append(["label": button.accessibilityLabel ?? button.currentTitle ?? "",
                                "identifier": button.accessibilityIdentifier ?? "",
                                "frame": rect(frame)])
            }
            for child in view.subviews { walk(child) }
        }
        walk(window)
        let measuredFrames = frames.merging(visibleFrames) { _, visible in visible }
        let fixedBounds = window.screen.fixedCoordinateSpace.bounds
        let topFixed = window.convert(CGPoint(x: window.bounds.midX, y: 0), to: window.screen.fixedCoordinateSpace)
        // Capture the rendered window in its own coordinate space. A headless
        // simulator's physical display can remain portrait after scene rotation.
        let format = UIGraphicsImageRendererFormat()
        format.scale = window.screen.scale
        let renderer = UIGraphicsImageRenderer(bounds: window.bounds, format: format)
        var rendered = false
        let screenshot = renderer.image { _ in
            rendered = window.drawHierarchy(in: window.bounds, afterScreenUpdates: true)
        }
        let directory = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
        guard rendered, let png = screenshot.pngData(),
              (try? png.write(to: directory.appendingPathComponent("layout.png"), options: .atomic)) != nil else { return }
        let report: [String: Any] = ["window": rect(window.bounds), "safeTop": window.safeAreaInsets.top,
            "fixedScreen": rect(fixedBounds), "topFixed": ["x": topFixed.x, "y": topFixed.y],
            "frames": measuredFrames.mapValues(rect), "visibleFrames": visibleFrames.mapValues(rect),
            "captureScale": format.scale, "captureMethod": "UIWindow.drawHierarchy",
            "navigationBars": bars, "buttons": buttons]
        let url = directory.appendingPathComponent("layout.json")
        if let data = try? JSONSerialization.data(withJSONObject: report, options: [.prettyPrinted, .sortedKeys]) {
            try? data.write(to: url, options: .atomic)
        }
    }
}

private struct LayoutFixture: View {
    @Environment(\.horizontalSizeClass) private var horizontalSizeClass
    @ObservedObject private var ideck = IDeckState.shared
    @ObservedObject private var jitState = LibraryJITState.shared
    @State private var tab = ProcessInfo.processInfo.arguments.contains("--settings") ? 1 : 0
    @State private var search = ""
    @State private var settingsSearch = ""
    @State private var settingsPage: LibrarySettingsPage? = .diagnostics
    @State private var settingsColumns: NavigationSplitViewVisibility = .all
    @State private var settingsCompactColumn: NavigationSplitViewColumn = .sidebar
    @State private var settingsPath = NavigationPath()
    @State private var layout = "cards"
    @State private var group = "platform"
    @State private var sort = "played"
    @State private var browser = false
    @State private var ideckAdvanced = true
    private var settingsQuery: String { settingsSearch }
    private var matchingSettingsPages: [LibrarySettingsPage] { LibrarySettingsPage.allCases }
    private func enableJIT() {}
    private func updateMenuContext() {}

    var body: some View {
        // PRODUCTION_NAVIGATION_ROOT
        .task {
            try? await Task.sleep(for: .seconds(1))
            if let scene = UIApplication.shared.connectedScenes.compactMap({ $0 as? UIWindowScene }).first {
                scene.requestGeometryUpdate(.iOS(interfaceOrientations: .landscapeRight))
            }
            if ProcessInfo.processInfo.arguments.contains("--collapsed-sidebar") {
                try? await Task.sleep(for: .seconds(0.8))
                settingsColumns = .detailOnly
            } else if ProcessInfo.processInfo.arguments.contains("--round-trip") {
                try? await Task.sleep(for: .seconds(1))
                switchTab(to: 0)
                try? await Task.sleep(for: .seconds(1))
                switchTab(to: 1)
                try? await Task.sleep(for: .seconds(1))
                settingsColumns = .detailOnly
                try? await Task.sleep(for: .seconds(1))
                settingsColumns = .all
                if !ProcessInfo.processInfo.arguments.contains("--settings") {
                    try? await Task.sleep(for: .seconds(1))
                    switchTab(to: 0)
                }
            }
            try? await Task.sleep(for: .seconds(3))
            LayoutReport.save()
        }
    }

    // PRODUCTION_NAVIGATION

    private var library: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 24) {
                HStack {
                    Label("Desktop", systemImage: "desktopcomputer")
                    Label("Steam Launcher", systemImage: "gamecontroller")
                    Label("Steam Big Picture Mode", systemImage: "gamecontroller.fill")
                }.buttonStyle(.bordered).padding(.vertical, 12)
                Text("Steam").font(.title.bold())
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 140))]) {
                    ForEach(0..<14) { index in
                        VStack(alignment: .leading) {
                            RoundedRectangle(cornerRadius: 14).fill(Color.blue.opacity(0.15))
                                .aspectRatio(2 / 3, contentMode: .fit)
                            Text("Game \(index + 1)").font(.headline)
                        }
                    }
                }
            }.padding(16)
        }.background(Measure(id: "library-content"))
    }
    private func settingsDetail(_ page: LibrarySettingsPage) -> some View {
        Form {
            Section {
                HStack(alignment: .center, spacing: 16) {
                    Image(systemName: page.symbol).font(.system(size: 24, weight: .semibold)).foregroundStyle(.white)
                        .frame(width: 52, height: 52).background(page.color.gradient, in: RoundedRectangle(cornerRadius: 13, style: .continuous))
                    VStack(alignment: .leading, spacing: 4) {
                        Text(page.title).font(.title3.bold())
                        Text(page.summary).font(.subheadline).foregroundStyle(.secondary)
                    }
                }.padding(.vertical, 6)
            }
            .listRowBackground(Color(uiColor: .secondarySystemGroupedBackground)
                .background(Measure(id: "settings-section")))
            Section("Diagnostics") {
                Toggle("Extended logging", isOn: .constant(true))
                Toggle("Liquid metal", isOn: .constant(false))
                Toggle("Disable card effects", isOn: .constant(false))
                Toggle("Use developer interface", isOn: .constant(false))
            }
        }
        .modifier(LibrarySettingsDetailMargins())
        .navigationTitle(page.title).navigationBarTitleDisplayMode(.inline)
        .background(Measure(id: "settings-detail"))
    }
}

@main struct LibraryLayoutSmokeApp: App {
    var body: some Scene { WindowGroup { LayoutFixture() } }
}
