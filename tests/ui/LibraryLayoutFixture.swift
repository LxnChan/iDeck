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
    static func save(name: String = "layout") {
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
                if marker.measurementID == "settings-row-content" {
                    var ancestor = view.superview
                    while let parent = ancestor {
                        if parent is UICollectionViewCell || parent is UITableViewCell {
                            visibleFrames["settings-section"] = parent.convert(parent.bounds, to: window)
                            break
                        }
                        ancestor = parent.superview
                    }
                }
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
              (try? png.write(to: directory.appendingPathComponent("\(name).png"), options: .atomic)) != nil else { return }
        // Sample the native card rather than supplying a test-only row background.
        func pixel(_ point: CGPoint) -> [Int] {
            guard let source = screenshot.cgImage,
                  let sample = source.cropping(to: CGRect(x: floor(point.x * format.scale),
                      y: floor(point.y * format.scale), width: 1, height: 1)) else { return [] }
            var rgba = [UInt8](repeating: 0, count: 4)
            rgba.withUnsafeMutableBytes { bytes in
                if let context = CGContext(data: bytes.baseAddress, width: 1, height: 1,
                    bitsPerComponent: 8, bytesPerRow: 4, space: CGColorSpaceCreateDeviceRGB(),
                    bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) {
                    context.draw(sample, in: CGRect(x: 0, y: 0, width: 1, height: 1))
                }
            }
            return rgba.prefix(3).map(Int.init)
        }
        var sectionColors: [String: [Int]] = [:]
        if let section = visibleFrames["settings-section"] {
            for (edge, x, outsideX, insideX) in [
                ("Leading", section.minX + 1, section.minX - 3, section.minX + 16),
                ("Trailing", section.maxX - 1, section.maxX + 3, section.maxX - 16)
            ] {
                sectionColors["top" + edge] = pixel(CGPoint(x: x, y: section.minY + 1))
                sectionColors["outside" + edge] = pixel(CGPoint(x: outsideX, y: section.minY + 16))
                sectionColors["inside" + edge] = pixel(CGPoint(x: insideX, y: section.minY + 16))
            }
        }
        let report: [String: Any] = ["window": rect(window.bounds), "safeTop": window.safeAreaInsets.top,
            "fixedScreen": rect(fixedBounds), "topFixed": ["x": topFixed.x, "y": topFixed.y],
            "frames": measuredFrames.mapValues(rect), "visibleFrames": visibleFrames.mapValues(rect),
            "captureScale": format.scale, "captureMethod": "UIWindow.drawHierarchy",
            "navigationBars": bars, "buttons": buttons, "settingsSectionColors": sectionColors]
        let url = directory.appendingPathComponent("\(name).json")
        if let data = try? JSONSerialization.data(withJSONObject: report, options: [.prettyPrinted, .sortedKeys]) {
            try? data.write(to: url, options: .atomic)
        }
    }
}

private struct LayoutFixture: View {
    let arguments: [String]
    let reportName: String
    let initialDelay: Double
    let stepDelay: Double
    let finalDelay: Double
    let onComplete: (() -> Void)?

    @Environment(\.horizontalSizeClass) private var horizontalSizeClass
    @ObservedObject private var ideck = IDeckState.shared
    @ObservedObject private var jitState = LibraryJITState.shared
    @State private var tab: Int
    @State private var search = ""
    @State private var settingsSearch = ""
    @State private var settingsPage: LibrarySettingsPage?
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

    init(arguments: [String] = ProcessInfo.processInfo.arguments,
         reportName: String = "layout",
         initialDelay: Double = 1.0,
         stepDelay: Double = 1.0,
         finalDelay: Double = 3.0,
         onComplete: (() -> Void)? = nil) {
        self.arguments = arguments
        self.reportName = reportName
        self.initialDelay = initialDelay
        self.stepDelay = stepDelay
        self.finalDelay = finalDelay
        self.onComplete = onComplete
        _tab = State(initialValue: arguments.contains("--settings") ? 1 : 0)
        _settingsPage = State(initialValue: arguments.contains("--diagnostics") ? .diagnostics : .runtime)
    }

    var body: some View {
        // PRODUCTION_NAVIGATION_ROOT
        .task {
            try? await Task.sleep(for: .seconds(initialDelay))
            if let scene = UIApplication.shared.connectedScenes.compactMap({ $0 as? UIWindowScene }).first {
                scene.requestGeometryUpdate(.iOS(interfaceOrientations: .landscapeRight))
            }
            if arguments.contains("--collapsed-sidebar") {
                try? await Task.sleep(for: .seconds(min(stepDelay, 0.8)))
                settingsColumns = .detailOnly
            } else if arguments.contains("--round-trip") {
                try? await Task.sleep(for: .seconds(stepDelay))
                switchTab(to: 0)
                try? await Task.sleep(for: .seconds(stepDelay))
                switchTab(to: 1)
                try? await Task.sleep(for: .seconds(stepDelay))
                settingsColumns = .detailOnly
                try? await Task.sleep(for: .seconds(stepDelay))
                settingsColumns = .all
                if !arguments.contains("--settings") {
                    try? await Task.sleep(for: .seconds(stepDelay))
                    switchTab(to: 0)
                }
            }
            try? await Task.sleep(for: .seconds(finalDelay))
            LayoutReport.save(name: reportName)
            onComplete?()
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
            settingsIntroduction(page)
            if page == .runtime {
                Section("JIT") {
                    Picker("JIT method", selection: .constant(0)) {
                        Text("Built-in StikJIT").tag(0)
                    }
                    Button("JIT setup") {}
                }
                Section {
                    Toggle("Madeira JIT shortcut", isOn: .constant(false))
                } footer: {
                    Text("When LocalDevVPN cannot reach this device, Enable JIT runs your Madeira JIT shortcut.")
                }
                Section("Memory & sync") {
                    LabeledContent("JIT pool", value: "Default (896 MB)")
                }
            } else {
                Section("Diagnostics") {
                    Toggle("Extended logging", isOn: .constant(true))
                    Toggle("Liquid metal", isOn: .constant(false))
                    Toggle("Disable card effects", isOn: .constant(false))
                    Toggle("Use developer interface", isOn: .constant(false))
                }
            }
        }
        .padding(.leading, arguments.contains("--flush-leading") ? -20 : 0)
        .modifier(LibrarySettingsDetailMargins())
        .navigationTitle(page.title).navigationBarTitleDisplayMode(.inline)
        .background(Measure(id: "settings-detail"))
    }
}

private struct BatchLayoutRunner: View {
    private static let scenarios: [(name: String, flags: [String])] = [
        ("library", []),
        ("settings", ["--settings"]),
        ("settings-diagnostics", ["--settings", "--diagnostics"]),
        ("settings-collapsed", ["--settings", "--collapsed-sidebar"]),
        ("settings-round-trip", ["--settings", "--round-trip"]),
        ("library-round-trip", ["--round-trip"]),
        ("settings-asymmetric", ["--settings", "--flush-leading"]),
    ]
    @State private var index = 0

    var body: some View {
        if index < Self.scenarios.count {
            let scenario = Self.scenarios[index]
            LayoutFixture(
                arguments: scenario.flags,
                reportName: scenario.name,
                initialDelay: index == 0 ? 1.0 : 0.25,
                stepDelay: 0.45,
                finalDelay: 1.0
            ) {
                LayoutReport.frames.removeAll()
                if index + 1 < Self.scenarios.count {
                    index += 1
                } else {
                    let directory = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
                    let marker = directory.appendingPathComponent("all-scenarios-done.txt")
                    try? Data("done\n".utf8).write(to: marker, options: .atomic)
                    index += 1
                }
            }
            .id(scenario.name)
        } else {
            Color.clear
        }
    }
}

@main struct LibraryLayoutSmokeApp: App {
    var body: some Scene {
        WindowGroup {
            if ProcessInfo.processInfo.arguments.contains("--all-scenarios") {
                BatchLayoutRunner()
            } else {
                LayoutFixture()
            }
        }
    }
}
