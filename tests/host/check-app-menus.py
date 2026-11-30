#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Exercise scene transitions and reject menu commands from inactive scenes."""
from pathlib import Path
import argparse
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
parser = argparse.ArgumentParser()
parser.add_argument('--require-swift', action='store_true')
args = parser.parse_args()
source = (ROOT / 'app/Madeira/MadeiraApp.swift').read_text(encoding='utf-8')
policy = source[source.index('enum AppMenuScene:'):source.index('// MARK: - Live menu context')]

# Responder validation and dispatch both recheck the current scene, even if an
# old menu or keyboard command survives a scene transition.
delegate = source[source.index('final class MadeiraAppDelegate:'):source.index('enum GameSessionOrientation')]
assert delegate.count('AppMenuContext.shared.allows(') == 2
assert 'context.allows(action)' in delegate
assert 'builder.remove(menu: .window)' not in delegate
assert 'builder.insertChild(navigation, atStartOfMenu: .window)' in delegate
assert 'exit(0)' not in delegate
assert 'library.requestQuit()' in delegate and 'steam.command(.exitGame)' in delegate
assert 'self?.refresh()' in source and 'UIMenuSystem.main.setNeedsRebuild()' in source

driver = r'''
func require(_ value: @autoclosure () -> Bool, _ message: String) {
    precondition(value(), message)
}
// Runtime ownership wins over the last selected tab, including launch and exit.
for settings in [false, true] {
    require(AppMenuScene.resolve(settings: settings, librarySession: false, desktop: false,
                                 steamSession: false) == (settings ? .settings : .home), "tab scene")
    for desktop in [false, true] {
        require(AppMenuScene.resolve(settings: settings, librarySession: true, desktop: desktop,
                                     steamSession: false) == (desktop ? .desktop : .game), "session overrides tab")
        require(AppMenuScene.resolve(settings: settings, librarySession: true, desktop: desktop,
                                     steamSession: true) == .desktop, "Steam shell owns surface")
    }
}
let launches: [AppMenuAction] = [.addGame, .launchDesktop, .launchSteam, .launchBigPicture]
let sessionActions: [AppMenuAction] = [.closeSession, .keyboard, .pointerLock, .touchControls, .resume, .sessionControls]
for scene in AppMenuScene.allCases {
    let menu = AppMenuLayout.forScene(scene)
    let commands = menu.file + menu.view + menu.window + menu.help
    require(Set(commands).count == commands.count, "duplicate menu command")
    require(menu.contains(.about) && menu.contains(.guide), "help always available")
    for launch in launches { require(menu.contains(launch) == (scene == .home), "stale launch rejected") }
    for command in sessionActions {
        require(menu.contains(command) == (scene == .desktop || scene == .game), "session command isolation")
    }
    for category in AppMenuAction.categories {
        require(menu.contains(category) == (scene == .settings), "category navigation stays in settings")
        require(category.destination != nil, "category has a destination")
    }
    require(menu.contains(.performance) == (scene == .game), "game overlay only")
    require(menu.contains(.sidebar) == (scene == .settings), "settings sidebar only")
}
// A retained command from every previous scene must remain unavailable unless
// it belongs to the destination scene's policy.
for oldScene in AppMenuScene.allCases {
    let old = AppMenuLayout.forScene(oldScene)
    for newScene in AppMenuScene.allCases where newScene != oldScene {
        let new = AppMenuLayout.forScene(newScene)
        if newScene == .game || newScene == .desktop {
            for command in old.file where launches.contains(command) {
                require(!new.contains(command), "launch shortcut cannot interrupt a session")
            }
        }
    }
}
print("PASS: four scenes, runtime precedence, settings routing, stale commands, and session isolation")
'''
swift = shutil.which('swiftc')
if not swift:
    if args.require_swift:
        raise SystemExit('swiftc is required for app menu checks')
    print('PASS: live menu validation, preserved system Window menu, and graceful close wiring')
    print('SKIP: production Swift menu policy executes in macOS CI')
    raise SystemExit(0)
with tempfile.TemporaryDirectory(prefix='ideck-app-menus-') as directory:
    directory = Path(directory)
    main = directory / 'main.swift'
    binary = directory / 'check'
    main.write_text('import Foundation\n' + policy + driver, encoding='utf-8')
    subprocess.run([swift, '-module-cache-path', str(directory / 'cache'), str(main), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
