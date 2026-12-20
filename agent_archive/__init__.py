import argparse
import errno
import json
import math
import sqlite3
import sys
import time
import yaml

from .core import Engine
from .fs import Failure
from .value import CHOICES


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Failure('INVALID_ARGUMENT')


COMMANDS = {
    'doctor': 'Validate configuration and initialize backends without network requests',
    'inspect': 'Scan one file or tree and report release restrictions',
    'archive': 'Back up by default, or verify and release with explicit cleanup intent',
    'restore': 'Restore a Ref or indexed ID without replacing an existing path',
    'status': 'Check the commit and manifest for a Ref or indexed ID',
    'verify': 'Read back and hash every object for a Ref or indexed ID',
    'evict': 'Release an explicitly authorized, sealed original after full readback',
    'shard-status': 'Check commit.json and all required local members before reuse',
    'list': 'List indexed snapshots, checking remote status for managed resources',
    'recover': 'Review interrupted transactions, repair Refs and roll back isolation',
    'reindex': 'Merge committed manifests into the local index',
    'history': 'Show resource versions in registration order',
    'trash': 'Show reversible retirements for a resource',
    'prune': 'Move eligible historical snapshots into trash',
    'purge': 'Maintenance only: permanently remove expired payloads',
    'pin': 'Protect a snapshot against retirement',
    'unpin': 'Remove snapshot protection',
    'untrash': 'Undo a reversible retirement',
}


def main():
    start = time.monotonic()
    argv = sys.argv[1:]
    result = dict(schema_version=1, operation=None, archive_id=None, state='FAILED',
                  ref_path=None, logical_bytes=0, blockers=[], next_action=None,
                  upload_bytes=0, download_bytes=0, peak_staging_bytes=0)
    parser = Parser(prog='agent-archive', allow_abbrev=False)
    parser.add_argument('--lock-timeout', type=float, default=10.0, help='lock wait in seconds (0 to 3600)')
    parser.add_argument('--json', action='store_true', help='emit one compact JSON result')
    subs = parser.add_subparsers(dest='operation', required=True)
    for op, description in COMMANDS.items():
        p = subs.add_parser(op, help=description, description=description, allow_abbrev=False)
        p.add_argument('--lock-timeout', type=float, default=argparse.SUPPRESS,
                       help='wait up to 10 seconds by default, 0 for immediate conflict reporting')
        p.add_argument('--json', action='store_true', default=argparse.SUPPRESS,
                       help='emit one compact JSON result')
        if op in ('archive','inspect','restore','status','verify','evict','shard-status'):
            p.add_argument('source')
        if op in ('archive','inspect','evict'):
            p.add_argument('--history-evidence', help='local audit note identifying completion and dependency checks')
        if op in ('archive','inspect'):
            p.add_argument('--value', choices=CHOICES, action='append', help='repeatable retention or disposal fact')
            p.add_argument('--value-evidence', help='local note supporting retention or disposal facts')
            p.add_argument('--intent', choices=('backup','cleanup'), default='backup')
            group = p.add_mutually_exclusive_group()
            group.add_argument('--select', action='append', help='one direct child filename, repeatable')
            group.add_argument('--from-commit', action='store_true', help='select files bound by commit.json')
            group.add_argument('--sqlite', choices=['exact','online'])
        if op == 'shard-status':
            p.add_argument('--count',type=int,help='check numbered 000..N-1 below this root')
        if op == 'archive':
            p.add_argument('--resource', help='explicitly supersede the current resource version')
            p.add_argument('--reason', required=True)
            p.add_argument('--tag', action='append', default=[])
        if op == 'list':
            p.add_argument('--tag')
        if op == 'restore':
            p.add_argument('--to', help='new target path, required with an ID')
        if op == 'evict':
            p.add_argument('--intent', choices=('cleanup',), help='explicitly release a previous backup')
        if op in ('archive','evict'):
            p.add_argument('--consumers-guarded', action='store_true',
                           help='confirm legacy readers check shard-status before trusting commit.json')
            p.add_argument('--sealed', action='store_true',
                           help='confirm all writers stopped, no active dependencies and acceptance of single-copy risk')
        if op in ('history','trash','prune','purge'):
            p.add_argument('resource')
        if op in ('pin','unpin','untrash'):
            p.add_argument('archive_id')
            p.add_argument('--resource', help='required if the snapshot is not indexed')
        if op in ('recover','evict','prune','purge'):
            p.add_argument('--dry-run', action='store_true')
        if op == 'reindex':
            p.add_argument('--backend', required=True)
    try:
        args = parser.parse_args(argv)
        result['operation'] = args.operation
        if not math.isfinite(args.lock_timeout) or not 0 <= args.lock_timeout <= 3600:
            raise Failure('INVALID_ARGUMENT')
        Engine(result).run(args)
    except Exception as exc:
        code = 'INTERNAL_ERROR'
        if isinstance(exc, Failure):
            code = str(exc)
        elif isinstance(exc, sqlite3.Error):
            code = 'INDEX_ERROR'
        elif isinstance(exc, OSError):
            code = {errno.ENOSPC:'NO_SPACE', errno.EEXIST:'TARGET_EXISTS',
                    errno.ENOENT:'NOT_FOUND'}.get(exc.errno,'IO_ERROR')
        elif isinstance(exc, (KeyError, ValueError, TypeError, yaml.YAMLError)):
            code = 'INVALID_DATA'
        result.update(error_code=code, blockers=[code])
        if result['operation'] in ('inspect','archive') and 'classification' not in result:
            protected=code in ('PROJECT_MANAGED','POLICY_DENIED','UNSUPPORTED_ENTRY','SOURCE_BUSY',
                               'PRODUCER_BUSY','SQLITE_WAL_PENDING','SQLITE_LOCK_FAILED')
            result.update(classification='PROTECTED' if protected else 'REVIEW',
                          classification_reasons=[code],recommendation='retain',direct_delete_authorized=False)
    result.pop('fingerprint', None)
    result['elapsed_seconds'] = round(time.monotonic()-start, 4)
    print(json.dumps(result, ensure_ascii=False, indent=None if '--json' in argv else 2))
    sys.exit(int('error_code' in result))
