#!/usr/bin/env python3
"""Read-only server2 identity/environment preflight. Python stdlib only.
Never executes models, imports numpy/pymoo, installs packages, or rewrites inputs.
The only write is an exclusively created report outside the source tree.
"""
import sys
sys.dont_write_bytecode = True
import argparse
import collections
import datetime
import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import struct
import sys
from pathlib import Path, PurePosixPath
try:
    from importlib import metadata
except ImportError:
    metadata = None


def within(path, root):
    try:
        return os.path.commonpath([str(path), str(root)]) == str(root)
    except ValueError:
        return False


def sha256(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def package_presence(name):
    rec = {'name': name, 'import_test_performed': False}
    try:
        spec = importlib.util.find_spec(name)
        rec['module_discoverable'] = spec is not None
        rec['module_origin'] = spec.origin if spec else None
    except (ImportError, AttributeError, ValueError) as exc:
        rec.update(module_discoverable=False, discovery_error=str(exc))
    try:
        rec['distribution_version'] = metadata.version(name) if metadata else None
    except metadata.PackageNotFoundError:
        rec['distribution_version'] = None
    return rec


def environment(root, output_parent):
    ram = None
    try:
        ram = os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE')
    except (ValueError, OSError, AttributeError):
        pass
    mem_available = None
    p = Path('/proc/meminfo')
    if p.is_file():
        for line in p.read_text(errors='replace').splitlines():
            if line.startswith('MemAvailable:'):
                mem_available = int(line.split()[1]) * 1024
    try:
        cpus_available = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cpus_available = None
    libc = None
    try:
        libc = os.confstr('CS_GNU_LIBC_VERSION')
    except (ValueError, OSError, AttributeError):
        pass
    return {'os': platform.system(), 'kernel': platform.release(),
            'architecture': platform.machine(), 'cpu_count': os.cpu_count(),
            'cpu_affinity_available': cpus_available, 'physical_ram_bytes': ram,
            'mem_available_bytes': mem_available,
            'disk_source': dict(zip(['total', 'used', 'free'], shutil.disk_usage(str(root)))),
            'disk_report': dict(zip(['total', 'used', 'free'], shutil.disk_usage(str(output_parent)))),
            'python': {'executable': sys.executable, 'version': platform.python_version()},
            'glibc_confstr': libc,
            'packages': [package_presence(x) for x in ['numpy', 'pymoo']],
            'note': 'Presence/version metadata only, no package import or model execution; RAM/CPU may exceed scheduler or cgroup allocation.'}


def binary_header(path, entry, env):
    with path.open('rb') as f:
        h = f.read(64)
    rec = {'header_hex': h[:20].hex(), 'executable_permission': os.access(str(path), os.X_OK)}
    if h.startswith(b'\x7fELF') and len(h) >= 20:
        endian = '<' if h[5] == 1 else '>'
        machine = struct.unpack(endian + 'H', h[18:20])[0]
        rec.update(format='ELF64' if h[4] == 2 else 'ELF32',
                   machine={62: 'x86_64', 183: 'aarch64', 3: 'x86'}.get(machine, 'machine_' + str(machine)))
    elif h[:4] in [bytes.fromhex('cffaedfe'), bytes.fromhex('feedfacf')]:
        rec.update(format='Mach-O', machine='not inspected')
    elif h.startswith(b'MZ'):
        rec.update(format='MZ/PE', machine='not inspected')
    else:
        rec.update(format='unknown', machine='unknown')
    host = {'amd64': 'x86_64', 'arm64': 'aarch64'}.get(env['architecture'].lower(), env['architecture'].lower())
    rec['linux_architecture_match'] = env['os'] == 'Linux' and rec['format'].startswith('ELF') and rec['machine'] == host
    rec['expected_header_match'] = rec['format'] == entry.get('expected_format') and rec['machine'] == entry.get('expected_machine')
    interp = entry.get('interpreter')
    rec['reference_interpreter'] = interp
    rec['reference_interpreter_exists_on_host'] = Path(interp).is_file() if interp and env['os'] == 'Linux' else False
    required = entry.get('required_glibc_min')
    match = re.search(r'(\d+)\.(\d+)', env.get('glibc_confstr') or '')
    host_glibc = tuple(map(int, match.groups())) if match else None
    rec['required_glibc_min'] = required
    rec['host_glibc_satisfies_reference'] = bool(host_glibc and required and host_glibc >= tuple(map(int, required.split('.'))))
    search_dirs = ['/lib/x86_64-linux-gnu', '/usr/lib/x86_64-linux-gnu', '/lib64', '/usr/lib64', '/lib', '/usr/lib']
    rec['reference_library_candidates'] = {name: [str(Path(directory) / name) for directory in search_dirs if (Path(directory) / name).is_file()] for name in entry.get('needed_libraries', [])}
    rec['dynamic_loader_test_performed'] = False
    return rec


def inspect_file(root, entry, env):
    rel = entry['relative_path']
    candidate = root / Path(*PurePosixPath(rel).parts)
    result = {'relative_path': rel, 'role': entry['role'], 'station': entry.get('station'),
              'expected_archive_sha256': entry['archive_sha256'], 'expected_bytes': entry['bytes']}
    if 'claude_target_sha256' in entry:
        result['expected_claude_target_sha256'] = entry['claude_target_sha256']
    try:
        actual = candidate.resolve(strict=True)
        if not within(actual, root):
            result.update(status='symlink_outside_source_root', readable=False)
            return result
        if not actual.is_file():
            result.update(status='not_regular_file', readable=False)
            return result
        result.update(readable=True, is_symlink=candidate.is_symlink(), actual_bytes=actual.stat().st_size)
        result['sha256'] = sha256(actual)
        result['archive_matches'] = result['sha256'] == entry['archive_sha256']
        target = entry.get('claude_target_sha256', entry['archive_sha256'])
        result['claude_target_matches'] = result['sha256'] == target
        if entry.get('claude_target_sha256'):
            result['status'] = 'claude_active_BB_variant' if result['claude_target_matches'] else 'archive_Gemini_old_BB_direction' if result['archive_matches'] else 'unknown_BB_direction'
        else:
            result['status'] = 'archive_matches' if result['archive_matches'] else 'hash_mismatch'
        result['recognized_reference_content'] = result['archive_matches'] or result['claude_target_matches']
        if entry['role'].startswith('binary_'):
            result['binary'] = binary_header(actual, entry, env)
        if entry['role'] in ['global', 'routing_global']:
            result['original_absolute_path_lines'] = [
                {'line': n, 'text': s.strip()}
                for n, s in enumerate(actual.read_text(errors='replace').splitlines(), 1)
                if not s.lstrip().startswith('#') and re.search(r'(^|\s)/(?:home|Users|Volumes|root)/', s)
            ]
            result['paths_rewritten'] = False
    except FileNotFoundError:
        result.update(status='missing', readable=False)
    except (OSError, RuntimeError, ValueError) as exc:
        result.update(status='read_error', readable=False, error=str(exc))
    return result


def load_manifest(path):
    data = json.loads(path.read_text(encoding='utf-8'))
    seen = set()
    for entry in data.get('files', []):
        rel = PurePosixPath(entry['relative_path'])
        if rel.is_absolute() or '..' in rel.parts or not rel.parts or '\\' in entry['relative_path']:
            raise ValueError('Unsafe relative path in manifest')
        if str(rel) in seen:
            raise ValueError('Duplicate file path in manifest')
        seen.add(str(rel))
        if not re.fullmatch('[0-9a-f]{64}', entry['archive_sha256']):
            raise ValueError('Invalid SHA256 in manifest')
        if entry.get('claude_target_sha256') and not re.fullmatch('[0-9a-f]{64}', entry['claude_target_sha256']):
            raise ValueError('Invalid alternate SHA256 in manifest')
    if not seen:
        raise ValueError('Manifest has no files')
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--server2-root', required=True, help='Existing unpacked from server2 directory itself')
    parser.add_argument('--output-report', required=True, help='NEW JSON file outside server2-root, parent must exist')
    parser.add_argument('--manifest', default=str(Path(__file__).with_name('reference_manifest.json')), help='Reference manifest (default next to script)')
    args = parser.parse_args(argv)
    try:
        root = Path(args.server2_root).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError('server2-root must be a directory')
        supplied_output = Path(args.output_report).expanduser()
        if supplied_output.exists() or supplied_output.is_symlink():
            raise ValueError('Refusing overwrite: output-report must not exist')
        parent = supplied_output.parent.resolve(strict=True)
        output = parent / supplied_output.name
        if within(output, root):
            raise ValueError('Refusing any report inside server2-root')
        manifest_path = Path(args.manifest).expanduser().resolve(strict=True)
        manifest = load_manifest(manifest_path)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(str(output), flags, 0o600)
    except (OSError, RuntimeError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print('Preflight refused: ' + str(exc), file=sys.stderr)
        return 3
    report = {'created_utc': datetime.datetime.now(datetime.timezone.utc).isoformat(),
              'server2_root': str(root), 'manifest_sha256': sha256(manifest_path),
              'manifest_file_count': len(manifest['files']),
              'read_only_policy': {'models_executed': False, 'packages_imported_for_tests': False,
                                   'dependencies_installed': False, 'source_files_changed': False,
                                   'only_created_file': str(output)}}
    code = 2
    try:
        env = environment(root, parent)
        report['environment'] = env
        results = []
        for number, entry in enumerate(manifest['files'], 1):
            results.append(inspect_file(root, entry, env))
            if number % 50 == 0:
                print('Hashed {}/{} reference files'.format(number, len(manifest['files'])), file=sys.stderr)
        report['files'] = results
        blockers = []
        if env['os'] != 'Linux':
            blockers.append('Non-Linux host: content checks completed; this is NOT READY for Linux model execution.')
        for pkg in env['packages']:
            if not pkg['module_discoverable'] or not pkg['distribution_version']:
                blockers.append('Missing or unrecorded Python package: ' + pkg['name'])
            elif pkg['name'] == 'pymoo' and pkg['distribution_version'] != '0.6.1.6':
                blockers.append('pymoo version differs from recorded historical version 0.6.1.6: ' + pkg['distribution_version'])
        for result in results:
            if not result.get('recognized_reference_content'):
                blockers.append(result['status'] + ': ' + result['relative_path'])
            elif not result.get('claude_target_matches'):
                blockers.append('BB direction is recognized old archive variant; submitted-Claude input differs. Do not overwrite automatically.')
            if 'binary' in result:
                binary = result['binary']
                if not (binary['expected_header_match'] and binary['linux_architecture_match'] and binary['executable_permission']):
                    blockers.append('Binary format/architecture/permission not ready: ' + result['relative_path'])
                if not binary['host_glibc_satisfies_reference']:
                    blockers.append('Host GLIBC requirement unconfirmed or insufficient: ' + result['relative_path'])
                if not binary['reference_interpreter_exists_on_host']:
                    blockers.append('Reference ELF interpreter unavailable: ' + result['relative_path'])
                if any(not paths for paths in binary['reference_library_candidates'].values()):
                    blockers.append('Some dynamic-library candidates unavailable in standard directories: ' + result['relative_path'])
        report['summary'] = {'file_status_counts': dict(collections.Counter(x['status'] for x in results)),
                             'archive_hash_match_count': sum(x.get('archive_matches', False) for x in results),
                             'claude_target_hash_match_count': sum(x.get('claude_target_matches', False) for x in results),
                             'static_prerequisites_satisfied': not blockers,
                             'status': 'STATIC_CHECKS_ONLY_NOT_EXECUTION_VALIDATED' if not blockers else 'NOT_READY',
                             'model_execution_validated': False, 'ready_for_long_run': False,
                             'blockers': blockers,
                             'follow_up': ['Confirm mounted paths and renderer-generated globals in the isolated working package.',
                                           'No automatic BB direction replacement; choose the protocol and explicitly stage its input.',
                                           'Presence metadata and static ELF checks do not verify ABI/import/loader/model success.',
                                           'Long-run readiness also requires shared-execution integration and a successful controlled model smoke run.']}
        code = 0 if not blockers else 2
    except Exception as exc:
        report['summary'] = {'status': 'PREFLIGHT_ERROR_NOT_READY', 'ready_for_long_run': False, 'error': str(exc)}
        code = 3
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write('\n')
    print(json.dumps({'status': report['summary']['status'], 'report': str(output), 'exit_code': code}, ensure_ascii=False))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
