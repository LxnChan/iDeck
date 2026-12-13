#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Execute queued compiler commands in parallel while preserving per-unit logs."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys


def parse_queue(path):
    raw = Path(path).read_bytes()
    if not raw:
        return []
    tokens = raw.split(b'\0')
    if tokens and tokens[-1] == b'':
        tokens.pop()
    tasks = []
    index = 0
    while index < len(tokens):
        argc = int(tokens[index].decode('utf-8'))
        end = index + 3 + argc
        if end > len(tokens):
            raise ValueError(f'truncated compile queue record at token {index}')
        name = tokens[index + 1].decode('utf-8')
        err_path = Path(tokens[index + 2].decode('utf-8'))
        argv = [part.decode('utf-8') for part in tokens[index + 3:end]]
        tasks.append((name, err_path, argv))
        index = end
    return tasks


def compile_task(task):
    name, err_path, argv = task
    err_path.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    err_path.write_bytes(result.stdout)
    return name, err_path, result.returncode, result.stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('queue', type=Path)
    parser.add_argument('--jobs', type=int, default=int(os.environ.get('JOBS') or os.cpu_count() or 8))
    parser.add_argument('--allow-empty', action='store_true')
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error('--jobs must be positive')
    tasks = parse_queue(args.queue)
    if not tasks:
        if args.allow_empty:
            print('\nResults: 0 succeeded, 0 failed')
            return 0
        print('ERROR: compile queue is empty', file=sys.stderr)
        return 1

    succeeded = 0
    failed = []
    with ThreadPoolExecutor(max_workers=min(args.jobs, len(tasks))) as pool:
        for name, err_path, code, output in pool.map(compile_task, tasks):
            if code == 0:
                print(f'  {name}... OK', flush=True)
                succeeded += 1
            else:
                print(f'  {name}... FAILED', flush=True)
                failed.append((name, err_path, output))

    print(f'\nResults: {succeeded} succeeded, {len(failed)} failed', flush=True)
    if failed:
        print('Failed: ' + ' '.join(name for name, _, _ in failed), flush=True)
        for name, err_path, output in failed:
            print(f'--- {name} ({err_path}) ---', file=sys.stderr, flush=True)
            sys.stderr.buffer.write(output)
            if output and not output.endswith(b'\n'):
                sys.stderr.buffer.write(b'\n')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
