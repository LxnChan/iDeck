#!/usr/bin/env python3
"""Inventory an IPA without extracting it. This is not license clearance."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
import plistlib
import tarfile
import threading
import zipfile
from pathlib import Path, PurePosixPath


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def audit(path, allow_signature_resources=False):
    findings, files, nested = [], [], []
    forbidden = {'steam.exe', 'steamwebhelper.exe', 'libcef.dll', 'loginusers.vdf',
                 'localconfig.vdf', 'embedded.mobileprovision'}

    def inspect(name, target=findings):
        p = PurePosixPath(name)
        if p.is_absolute() or '..' in p.parts:
            target.append({'path': name, 'reason': 'unsafe archive path'})
        if (p.name.lower() in forbidden or p.name.lower().startswith('ssfn')
                or p.suffix.lower() in {'.p12', '.p8', '.key', '.mobileprovision'}
                or ('_CodeSignature' in p.parts and not allow_signature_resources)):
            target.append({'path': name, 'reason': 'excluded payload or signing material'})

    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        if len(names) != len(set(names)):
            raise ValueError('duplicate ZIP paths')
        info_paths = [n for n in names
                      if n.startswith('Payload/') and n.count('/') == 2
                      and n.endswith('.app/Info.plist')]
        if len(info_paths) != 1:
            raise ValueError('expected exactly one main app')
        info = plistlib.loads(z.read(info_paths[0]))
        entries = z.infolist()

    local = threading.local()
    opened = []
    lock = threading.Lock()

    def thread_zip():
        archive = getattr(local, 'archive', None)
        if archive is None:
            archive = zipfile.ZipFile(path)
            local.archive = archive
            with lock:
                opened.append(archive)
        return archive

    def check_entry(entry):
        local_findings = []
        inspect(entry.filename, local_findings)
        if entry.is_dir():
            return local_findings, None, ()
        data = thread_zip().read(entry)  # also checks each CRC
        record = {
            'path': entry.filename,
            'bytes': len(data),
            'sha256': hashlib.sha256(data).hexdigest(),
            'wine_builtin_marker': data.startswith(b'MZ') and b'Wine builtin DLL' in data[:256],
        }
        entry_nested = []
        if entry.filename.endswith('prefix-template.tar.gz'):
            with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
                for member in tar:
                    inspect(member.name, local_findings)
                    entry_nested.append(member.name)
                    if member.issym() or member.islnk():
                        inspect(member.linkname, local_findings)
        return local_findings, record, entry_nested

    try:
        workers = min(len(entries) or 1, os.cpu_count() or 4, 8)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for local_findings, record, entry_nested in pool.map(check_entry, entries):
                findings.extend(local_findings)
                if record is not None:
                    files.append(record)
                if entry_nested:
                    nested.extend(entry_nested)
    finally:
        for archive in opened:
            archive.close()

    return {'ipa_sha256': file_sha256(path),
            'version': info.get('CFBundleShortVersionString'),
            'build': info.get('CFBundleVersion'),
            'bundle_id': info.get('CFBundleIdentifier'), 'files': files,
            'prefix_members': nested, 'findings': findings,
            'limits': 'Name/structure checks are not exhaustive secret scanning, '
                      'binary provenance, license approval, or runtime validation.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ipa', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--allow-signature-resources', action='store_true',
                        help='Allow CodeResources for an independently verified ad-hoc signed package')
    args = parser.parse_args()
    result = audit(args.ipa, allow_signature_resources=args.allow_signature_resources)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(f"Inventoried {len(result['files'])} files; {len(result['findings'])} findings")
    raise SystemExit(1 if result['findings'] else 0)
