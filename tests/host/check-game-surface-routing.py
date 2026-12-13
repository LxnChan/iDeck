#!/usr/bin/env python3
"""Exercise the native surface's actual hit test with host UIKit stubs."""
from pathlib import Path
import os
import subprocess
import tempfile

root = Path(__file__).resolve().parents[2]
source = (root / 'app/Madeira/ContentView.swift').read_text()
section = source.split('final class MetalHostView: UIView {', 1)[1]
method = section[section.index('    override func hitTest'):section.index('    override var isHidden')]
stubs = r'''
import Foundation
#if canImport(CoreGraphics)
import CoreGraphics
#endif
class UIEvent {}
class Controller { var presentedViewController: Controller? }
class UIView {
    var isHidden = false, isUserInteractionEnabled = true
    var alpha = 1.0
    var window: Window?
    var bounds = CGRect(x: 0, y: 0, width: 300, height: 200)
    var offset = CGPoint.zero
    func convert(_ p: CGPoint, to view: UIView) -> CGPoint {
        CGPoint(x: p.x + offset.x - view.offset.x, y: p.y + offset.y - view.offset.y)
    }
    func hitTest(_ p: CGPoint, with event: UIEvent?) -> UIView? {
        !isHidden && alpha > 0.01 && isUserInteractionEnabled && bounds.contains(p) ? self : nil
    }
}
class Window: UIView { var rootViewController: Controller? = Controller() }
class MetalBackedView: UIView { static var keyboardTarget: MetalBackedView? }
class LibraryModel {
    static let shared = LibraryModel()
    var blocksGameplayTouch = false
}
class IDeckState {
    static var enabled = false
    static let shared = IDeckState()
    var menu = false
}
'''
tests = r'''
let window = Window(), target = MetalBackedView(), surface = Surface()
window.window = window; target.window = window; surface.window = window
MetalBackedView.keyboardTarget = target
let p = CGPoint(x: 10, y: 20)
assert(surface.hitTest(p, with: nil) === target)
// Rendering and input share coordinates, including an inset game surface.
surface.offset = CGPoint(x: 40, y: 30)
assert(surface.hitTest(p, with: nil) === target)
target.offset = CGPoint(x: 100, y: 100)
assert(surface.hitTest(p, with: nil) == nil)
target.offset = .zero
assert(surface.hitTest(CGPoint(x: -1, y: 20), with: nil) == nil)
assert(surface.hitTest(CGPoint(x: 301, y: 20), with: nil) == nil)
LibraryModel.shared.blocksGameplayTouch = true
assert(surface.hitTest(p, with: nil) == nil)
LibraryModel.shared.blocksGameplayTouch = false
IDeckState.enabled = true; IDeckState.shared.menu = true
assert(surface.hitTest(p, with: nil) == nil)
IDeckState.shared.menu = false
window.rootViewController!.presentedViewController = Controller()
assert(surface.hitTest(p, with: nil) == nil)
window.rootViewController!.presentedViewController = nil
target.window = Window()
assert(surface.hitTest(p, with: nil) == nil)
target.window = window
surface.isHidden = true
assert(surface.hitTest(p, with: nil) == nil)
surface.isHidden = false; surface.isUserInteractionEnabled = false
assert(surface.hitTest(p, with: nil) == nil)
surface.isUserInteractionEnabled = true; target.isHidden = true
assert(surface.hitTest(p, with: nil) == nil)
target.isHidden = false
assert(surface.hitTest(p, with: nil) === target)
MetalBackedView.keyboardTarget = nil
assert(surface.hitTest(p, with: nil) == nil)
print("PASS: native surface routes touches to the game; coordinates, menus, modals, stale windows and visibility")
'''
with tempfile.TemporaryDirectory() as folder:
    folder = Path(folder)
    src = folder / 'test.swift'
    src.write_text(stubs + '\nclass Surface: UIView {\n' + method + '}\n' + tests)
    subprocess.run([os.environ.get('SWIFTC', 'swiftc'), str(src), '-o', str(folder / 'test')], check=True)
    subprocess.run([str(folder / 'test')], check=True)
