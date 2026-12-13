#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Export committed runtime sources and tracked text build patches, never build trees."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import importlib.util
import json
import os
import posixpath
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tarfile
import tempfile
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[2]
PREFIX = 'source/iDeck'
DISABLED = (
    'FEX/External/fex-gcc-target-tests-bins',
    'FEX/External/fex-gvisor-tests-bins',
    'FEX/External/fex-posixtest-bins',
    'FEX/Source/Tests/TestBins',
)
BINARY_SUFFIXES = {'.a', '.o', '.dll', '.exe', '.dylib', '.metallib', '.ipa'}
PRIVATE_SUFFIXES = {'.p12', '.p8', '.key', '.mobileprovision'}


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args])


def excluded(name):
    path = PurePosixPath(name)
    return ('.git' in path.parts or path.suffix.lower() in PRIVATE_SUFFIXES or
            path.name.lower() in {'loginusers.vdf', 'localconfig.vdf', 'steam.exe',
                                 'steamwebhelper.exe', 'libcef.dll'} or
            path.name.lower().startswith('ssfn') or
            any(name == base or name.startswith(base + '/') for base in DISABLED))


def origin(repo):
    result = subprocess.run(['git', '-C', str(repo), 'remote', 'get-url', 'origin'],
                            capture_output=True, text=True)
    if result.returncode:
        return None
    url = result.stdout.strip()
    if '://' in url:
        parsed = urlsplit(url)
        if parsed.scheme not in {'https', 'http', 'ssh', 'git'}:
            return None
        return urlunsplit((parsed.scheme, parsed.netloc.rsplit('@', 1)[-1],
                           parsed.path, '', ''))
    return url if url.startswith('git@') else None


def discover(repo, label, manifest, expected=None):
    if not (repo / '.git').exists():
        raise ValueError('required source Git checkout is missing: ' + label)
    head = git(repo, 'rev-parse', 'HEAD').decode().strip()
    if expected and head != expected:
        raise ValueError('source checkout differs from committed pin: ' + label)
    result = [(repo, label, head)]
    for entry in git(repo, 'ls-tree', '-rz', '--full-tree', 'HEAD').split(b'\0'):
        if not entry:
            continue
        info, raw_name = entry.split(b'\t', 1)
        if not info.startswith(b'160000 '):
            continue
        child = raw_name.decode('utf-8')
        child_label = (label + '/' + child).lstrip('/')
        pin = info.split()[2].decode()
        manifest['pins'][child_label] = pin
        if excluded(child_label) or not (repo / child / '.git').exists():
            manifest['excluded'].append({'path': child_label, 'revision': pin,
                                         'reason': 'disabled test input' if excluded(child_label)
                                         else 'uninitialized optional submodule'})
            if not label and child in {'FEX', 'wine', 'dxmt'}:
                raise ValueError('required runtime submodule is uninitialized: ' + child)
            continue
        result.extend(discover(repo / child, child_label, manifest, pin))
    return result


def tracked_patch(repo, label):
    names = []
    excluded_items = []
    for entry in git(repo, 'diff', '--no-ext-diff', '--no-renames', '--numstat',
                     '-z', 'HEAD').split(b'\0'):
        if not entry:
            continue
        added, removed, raw_name = entry.split(b'\t', 2)
        name = raw_name.decode('utf-8')
        full_name = (label + '/' + name).lstrip('/')
        if added == b'-' or removed == b'-' or PurePosixPath(name).suffix.lower() in BINARY_SUFFIXES:
            excluded_items.append({'path': full_name, 'reason': 'binary working-tree change'})
        elif not excluded(full_name) and not (repo / name / '.git').exists():
            names.append(name)
    if not names:
        return b'', excluded_items
    return git(repo, 'diff', '--no-ext-diff', '--no-renames', 'HEAD', '--', *names), excluded_items


def add_bytes(archive, name, data):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o644
    archive.addfile(info, io.BytesIO(data))


def file_sha(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def package(output, root=ROOT, *, inherited_dependencies=None, additional_sources=()):
    root, output = Path(root).resolve(), Path(output).resolve()
    if output.exists():
        raise ValueError('refusing to overwrite source package: ' + str(output))
    manifest = {'schema': 1, 'source_root': PREFIX, 'pins': {}, 'sources': [],
                'patches': [], 'excluded': [],
                'limits': 'Committed Git sources plus tracked text build changes. '
                          'System SDKs, binary build outputs and unchanged companion '
                          'runtime source obligations are supplied separately.'}
    repos = discover(root, '', manifest)
    verified_sources = []
    for path, expected, url in additional_sources:
        path = Path(path)
        if not path.name.endswith(('.tar.gz', '.tar.xz')) or file_sha(path) != expected:
            raise ValueError('downloaded source archive hash mismatch or invalid name: ' + path.name)
        name = 'source/dependencies/' + path.name
        if any(item[0] == name for item in verified_sources):
            raise ValueError('duplicate downloaded source archive: ' + path.name)
        verified_sources.append((name, path, expected, url))
    if verified_sources:
        manifest['downloaded_sources'] = [
            {'path': name, 'sha256': expected, 'origin': url}
            for name, _, expected, url in verified_sources]
    # Historical diagnostic builds use verified companion archives for unchanged
    # precompiled dependencies, rather than claiming today's dependency pins.
    if inherited_dependencies is not None:
        if not inherited_dependencies:
            raise ValueError('verified inherited dependency archives are required')
        manifest['inherited_dependencies'] = []
        for path, expected in inherited_dependencies:
            path = Path(path)
            if file_sha(path) != expected:
                raise ValueError('inherited dependency archive hash mismatch: ' + path.name)
            manifest['inherited_dependencies'].append({'path': path.name, 'sha256': expected})
    for label, variable in (() if inherited_dependencies is not None else
                           (('toolchains/llvm-project', 'RUNTIME_LLVM_SOURCE'),
                            ('research/freetype', 'RUNTIME_FREETYPE_SOURCE'))):
        repos.extend(discover(Path(os.environ.get(variable, str(root / label))).resolve(),
                              label, manifest))
    output.parent.mkdir(parents=True, exist_ok=True)
    pigz = shutil.which('pigz')
    compressor = None
    try:
        with tempfile.TemporaryDirectory(prefix='ideck-source-archive-') as temp:
            temp_dir = Path(temp)

            def prepare_repo(item):
                index, (repo, label, head) = item
                exported = temp_dir / f'source-{index}.tar'
                subprocess.run(['git', '-C', str(repo), 'archive', '--format=tar',
                                '--output', str(exported), 'HEAD'], check=True)
                archive_sha = file_sha(exported)
                repo_origin = origin(repo)
                patch, excluded_items = tracked_patch(repo, label)
                return repo, label, head, exported, archive_sha, repo_origin, patch, excluded_items

            workers = min(len(repos) or 1, os.cpu_count() or 4, 8)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                prepared = list(pool.map(prepare_repo, enumerate(repos)))

            if pigz:
                with output.open('wb') as out_stream:
                    compressor = subprocess.Popen(
                        [pigz, '-1', '-c'],
                        stdin=subprocess.PIPE,
                        stdout=out_stream,
                    )
                    tar_ctx = tarfile.open(
                        fileobj=compressor.stdin,
                        mode='w|',
                        format=tarfile.PAX_FORMAT,
                        bufsize=1024 * 1024,
                    )
                    with tar_ctx as destination:
                        _write_bundle(destination, verified_sources, prepared, manifest)
                    compressor.stdin.close()
                    rc = compressor.wait()
                    compressor = None
                    if rc != 0:
                        raise RuntimeError(f'pigz exited with status {rc}')
            else:
                with tarfile.open(output, 'w:gz', format=tarfile.PAX_FORMAT,
                                  compresslevel=1) as destination:
                    _write_bundle(destination, verified_sources, prepared, manifest)
    except BaseException:
        if compressor is not None:
            if compressor.stdin:
                compressor.stdin.close()
            compressor.terminate()
            compressor.wait()
        output.unlink(missing_ok=True)
        raise
    print(f'Exported {len(repos)} Git source trees to {output}')
    return manifest


def _write_bundle(destination, verified_sources, prepared, manifest):
    for name, path, expected, _ in verified_sources:
        # Recheck immediately before reading so a replaced build input
        # cannot silently become the corresponding-source archive.
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError('downloaded source changed during export: ' + path.name)
        add_bytes(destination, name, data)
    for _, label, head, exported, archive_sha, repo_origin, patch, excluded_items in prepared:
        manifest['excluded'].extend(excluded_items)
        count = 0
        with tarfile.open(exported, 'r:') as source:
            for member in source:
                name = (label + '/' + member.name).lstrip('/')
                if excluded(name):
                    manifest['excluded'].append({'path': name, 'reason': 'excluded archive input'})
                    continue
                path = PurePosixPath(name)
                if path.is_absolute() or '..' in path.parts:
                    raise ValueError('unsafe Git archive path: ' + name)
                member.name = PREFIX + '/' + name
                member.pax_headers = {}
                if member.issym():
                    target = posixpath.normpath(posixpath.join(
                        str(PurePosixPath(member.name).parent), member.linkname))
                    if (PurePosixPath(member.linkname).is_absolute() or
                            not target.startswith(PREFIX + '/') or '.git' in PurePosixPath(target).parts):
                        raise ValueError('unsafe Git archive symlink: ' + name)
                if member.islnk():
                    member.linkname = PREFIX + '/' + (label + '/' + member.linkname).lstrip('/')
                destination.addfile(member, source.extractfile(member) if member.isfile() else None)
                count += 1
        exported.unlink(missing_ok=True)
        manifest['sources'].append({'path': label or '.', 'revision': head,
                                    'origin': repo_origin, 'git_archive_sha256': archive_sha,
                                    'members': count})
        if patch:
            name = 'build-changes/' + (label.replace('/', '__') or 'iDeck') + '.patch'
            add_bytes(destination, name, patch)
            manifest['patches'].append({'path': name, 'repository': label or '.',
                                        'sha256': hashlib.sha256(patch).hexdigest()})
    add_bytes(destination, 'SOURCE_MANIFEST.json',
              (json.dumps(manifest, indent=2) + '\n').encode())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--mesa-sources', type=Path,
                        help='Include exact Mesa and DirectX-Headers source archives from this directory')
    parser.add_argument('--d3d8to9-sources', type=Path,
                        help='Include the verified D3D8 frontend source archive from this directory')
    args = parser.parse_args()
    extra = []
    if args.mesa_sources:
        spec = importlib.util.spec_from_file_location('mesa_source_pins', ROOT / 'build/mesa-d3d12/build.py')
        mesa = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mesa)
        extra = [(args.mesa_sources / name, expected, url)
                 for name, (url, expected, _) in mesa.SOURCES.items()]
    if args.d3d8to9_sources:
        spec = importlib.util.spec_from_file_location('d3d8_source_pins', ROOT / 'build/d3d8to9/build.py')
        d3d8 = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(d3d8)
        extra.append((args.d3d8to9_sources / d3d8.SOURCE, d3d8.SHA256, d3d8.URL))
    package(args.output, additional_sources=extra)
