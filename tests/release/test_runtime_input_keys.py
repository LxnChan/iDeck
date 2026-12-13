# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Check runtime cache invalidation boundaries without a compiler or build assets."""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "runtime_input_key", ROOT / "tools/build/runtime-input-key.py")
runtime_key = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime_key)


class RuntimeInputKeyChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="ideck-runtime-keys-")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.pins = {"FEX": "1" * 40, "wine": "2" * 40, "dxmt": "3" * 40}
        self.versioned = {
            "build/gnutls-ios/build.sh": b"gnutls recipe",
            "build/gnutls-ios/src/SHA256SUMS": b"pinned dependency hashes",
            "build/ffmpeg/build.sh": b"ffmpeg recipe",
            "build/freetype-ios/build.sh": b"freetype recipe",
            "build/ntdll-unix/virtual_ios.c": b"native Wine bridge",
            "build/ntdll-unix/steam_crashhandler_policy.h": b"Steam load policy",
            "build/fex-ios/build.sh": b"native FEX recipe",
            "build/wine-pe/build-ntdll.sh": b"Windows Wine recipe",
            "build/wintypes-compat/build.sh": b"Windows compatibility helper",
            "build/dxmt-ios/build-pe.sh": b"Windows DXMT recipe",
            "build/hidpad/hidparse_ios.c": b"native HID parser",
            "build/madeira_cfg.h": b"shared native configuration reader",
            "app/Madeira/Winios/WiniosGamepad.h": b"native gamepad ABI",
            "build/fex-ios/fex-cpuid-bmi-fma.patch": b"existing FEX patch",
            "build/dxmt-patches/existing.patch": b"existing DXMT patch",
            "tools/build/build-wine.sh": b"shared header generator",
            "tools/build/sync-gnutls-libs.sh": b"dependency archive staging",
            "tools/build/setup-llvm-mingw.sh": b"pinned Windows toolchain",
            "tools/build/build-native-runtime.sh": b"native build commands",
            "tools/build/build-wine-unix.sh": b"native Wine build commands",
            "tools/build/parallel-compile.py": b"parallel compiler runner",
            "tools/build/build-windows-runtime.sh": b"Windows build commands",
            "madeira-d3d12/src/unix/madeira_ir_unix.mm": b"native converter service",
            ".github/workflows/build-ipa.yml": b"build workflow",
            "app/Madeira/aarch64-windows/ideck-control.dll": b"versioned companion PE",
            "app/Madeira/FEXBridge.mm": b"app bridge compiled by Xcode",
            "docs/RUNTIME_SYNC.md": b"documentation",
        }
        for name, content in self.versioned.items():
            self.write(name, content)
        self.tracked = list(self.versioned) + list(self.pins)

    def write(self, name, content):
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def git_output(self, arguments, **kwargs):
        self.assertEqual(arguments[:3], ["git", "-C", str(self.work)])
        if arguments[3:] == ["ls-files", "-z"]:
            return ("\0".join(self.tracked) + "\0").encode()
        self.assertEqual(arguments[3], "rev-parse")
        revision = arguments[4]
        self.assertTrue(revision.startswith("HEAD:"))
        return self.pins[revision.split(":", 1)[1]] + "\n"

    def keys(self, release_tag="v0.1.3-alpha.5"):
        output = self.work / "github-output"
        output.write_bytes(b"")
        with mock.patch.object(runtime_key, "ROOT", self.work), \
                mock.patch.object(runtime_key.subprocess, "check_output",
                                  side_effect=self.git_output), \
                mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(output),
                                             "RUNTIME_RELEASE_TAG": release_tag}):
            runtime_key.main()
        values = dict(line.split("=", 1)
                      for line in output.read_text(encoding="utf-8").splitlines())
        self.assertEqual(set(values), {"dependency", "headers", "windows", "native",
                                       "native_fex", "native_wine", "native_dxmt"})
        for value in values.values():
            self.assertRegex(value, r"^[0-9a-f]{64}$")
        return values

    def assert_changed_groups(self, before, after, expected):
        changed = {group for group in before if before[group] != after[group]}
        self.assertEqual(changed, set(expected))

    def test_generated_objects_and_copied_ignored_assets_do_not_change_keys(self):
        before = self.keys()
        assets = (
            "build/ntdll-unix/obj/virtual.o",
            "build/wine-pe/obj/arm64ec/ntdll.dll",
            "build/dxmt-ios/obj/shader.o",
            "FEX/build-ios/FEXCore/Source/libFEXCore.a",
            "dxmt/build-arm64ec/src/d3d11/d3d11.dll",
            "app/Madeira/libFEXCore.a",
            "app/Madeira/libntdll_unix.a",
            "app/Madeira/libdxmt_combined.a",
            "app/Madeira/prefix-template.tar.gz",
            "app/Frameworks/StikJIT.xcframework/ios-arm64/StikJIT.framework/StikJIT",
            "toolchains/gnutls-ios/lib/libgnutls.a",
        )
        for name in assets:
            self.write(name, b"first generated or downloaded build output")
        self.assertEqual(self.keys(), before)
        for name in assets:
            self.write(name, b"different output from a rebuild or new release download")
        self.assertEqual(self.keys(), before)

    def test_versioned_native_bridge_invalidates_native_cache(self):
        before = self.keys()
        self.write("build/ntdll-unix/virtual_ios.c", b"updated source bridge protocol")
        self.assert_changed_groups(before, self.keys(), {"native", "native_wine"})

    def test_steam_load_policy_header_invalidates_native_cache(self):
        before = self.keys()
        self.write("build/ntdll-unix/steam_crashhandler_policy.h", b"updated Steam load policy")
        self.assert_changed_groups(before, self.keys(), {"native", "native_wine"})

    def test_versioned_cpu_and_graphics_patches_invalidate_both_runtime_caches(self):
        expected = {
            "build/fex-ios/fex-cpuid-bmi-fma.patch": {"windows", "native", "native_fex"},
            "build/dxmt-patches/existing.patch": {"windows", "native", "native_dxmt"},
        }
        for name, groups in expected.items():
            with self.subTest(patch=name):
                before = self.keys()
                self.write(name, b"updated versioned patch")
                self.assert_changed_groups(before, self.keys(), groups)
                self.write(name, self.versioned[name])

    def test_each_source_pin_invalidates_runtime_caches_but_not_dependencies(self):
        expected_by_pin = {
            "FEX": {"windows", "native", "native_fex"},
            "wine": {"windows", "native", "native_wine", "headers"},
            "dxmt": {"windows", "native", "native_dxmt"},
        }
        for name in self.pins:
            with self.subTest(component=name):
                before = self.keys()
                original = self.pins[name]
                self.pins[name] = "9" * 40
                self.assert_changed_groups(before, self.keys(), expected_by_pin[name])
                self.pins[name] = original

    def test_dependency_recipe_invalidates_dependencies_and_native_cache(self):
        before = self.keys()
        self.write("build/gnutls-ios/build.sh", b"updated GnuTLS configuration")
        self.assert_changed_groups(before, self.keys(), {"dependency", "native", "native_wine"})

    def test_shared_header_and_toolchain_recipes_invalidate_their_consumers(self):
        for name in ("tools/build/build-wine.sh", "tools/build/setup-llvm-mingw.sh"):
            with self.subTest(recipe=name):
                before = self.keys()
                self.write(name, b"updated common build behavior")
                self.assert_changed_groups(before, self.keys(), {"headers", "windows", "native", "native_wine"})
                self.write(name, self.versioned[name])

    def test_dependency_staging_recipe_invalidates_native_consumers(self):
        before = self.keys()
        self.write("tools/build/sync-gnutls-libs.sh", b"updated library staging")
        self.assert_changed_groups(before, self.keys(), {"dependency", "native", "native_wine"})

    def test_workflow_scheduling_and_packaging_do_not_invalidate_binaries(self):
        before = self.keys()
        self.write(".github/workflows/build-ipa.yml", b"changed cache reporting and step order")
        self.assertEqual(self.keys(), before)

    def test_companion_release_change_invalidates_windows_farm_only(self):
        self.assert_changed_groups(self.keys(), self.keys("different-companion-release"),
                                   {"windows"})

    def test_native_fex_and_converter_changes_do_not_rebuild_windows_farms(self):
        expected = {
            "build/fex-ios/build.sh": {"native", "native_fex"},
            "tools/build/build-native-runtime.sh": {"native"},
            "tools/build/build-wine-unix.sh": {"native", "native_wine"},
            "build/hidpad/hidparse_ios.c": {"native", "native_wine"},
            "build/madeira_cfg.h": {"native", "native_wine"},
            "app/Madeira/Winios/WiniosGamepad.h": {"native", "native_wine"},
            "madeira-d3d12/src/unix/madeira_ir_unix.mm": {"native", "native_dxmt"},
        }
        for name, groups in expected.items():
            with self.subTest(source=name):
                before = self.keys()
                self.write(name, b"updated native build input")
                self.assert_changed_groups(before, self.keys(), groups)
                self.write(name, self.versioned[name])

    def test_windows_recipe_changes_do_not_rebuild_native_libraries(self):
        for name in ("tools/build/build-windows-runtime.sh", "build/wintypes-compat/build.sh",
                     "build/wine-pe/build-ntdll.sh", "build/dxmt-ios/build-pe.sh"):
            with self.subTest(source=name):
                before = self.keys()
                self.write(name, b"updated Windows build input")
                self.assert_changed_groups(before, self.keys(), {"windows"})
                self.write(name, self.versioned[name])

    def test_versioned_companion_pe_bytes_invalidate_windows_cache(self):
        before = self.keys()
        self.write("app/Madeira/aarch64-windows/ideck-control.dll", b"updated companion PE")
        self.assert_changed_groups(before, self.keys(), {"windows"})

    def test_app_only_edits_do_not_rebuild_cached_runtime_libraries(self):
        before = self.keys()
        self.write("app/Madeira/FEXBridge.mm", b"updated app-side bridge")
        self.write("docs/RUNTIME_SYNC.md", b"updated validation notes")
        self.assertEqual(self.keys(), before)

    def test_git_file_listing_order_does_not_change_cache_identity(self):
        before = self.keys()
        self.tracked.reverse()
        self.assertEqual(self.keys(), before)


if __name__ == "__main__":
    unittest.main()
