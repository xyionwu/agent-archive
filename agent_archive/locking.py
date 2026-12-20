"""Local cooperative locks. Only admission is serialized, never the transfer."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import random
import time
import unicodedata
import uuid

from .fs import check, decode, encode, path, Failure
from .snapshot import valid_id


def plan(engine, args):
    op = args.operation
    rid = getattr(args, 'resource', None)
    target = None
    if op in ('archive', 'inspect', 'shard-status'):
        target = path(args.source)
    elif op == 'evict':
        record = engine.tx / (valid_id(args.source) + '.json')
        check(record.is_file(), 'POLICY_DENIED')
        job = decode(record.read_bytes())
        target = path(job['src'])
        rid = job.get('ref', {}).get('resource_id')
    elif op in ('restore', 'status', 'verify'):
        ref = engine.lookup(args.source)
        engine.input_ref = ref
        rid = ref.get('resource_id')
        if op == 'restore':
            check(args.to or args.source.endswith('.archive-ref'), 'TARGET_REQUIRED')
            target = path(args.to or path(args.source).with_name(ref['original_name']))
    elif op in ('pin', 'unpin', 'untrash') and not rid:
        aid = valid_id(args.archive_id)
        rid = next((r.get('resource_id') for r in engine.index(None)
                    if r['archive_id'] == aid), None)
        check(rid, 'POLICY_DENIED')
    guards = []
    if target:
        if op in ('inspect', 'archive', 'evict') or (op == 'restore' and not args.to):
            entry = engine.scope.get('entries', {}).get(str(target), {})
            guards = entry.get('locks', [])
        target = unicodedata.normalize('NFD', str(target).casefold())
    if op == 'archive' and getattr(args,'intent',None) == 'cleanup':
        op = 'evict'
    return dict(pid=os.getpid(), operation=op, target=target, resource=rid,
                guards=guards, maintenance=op in ('recover', 'reindex'))


def conflict(a, b):
    if a['maintenance'] or b['maintenance']:
        return 'maintenance'
    ops = {a['operation'], b['operation']}
    if a['resource'] and a['resource'] == b['resource']:
        if ops.intersection({'pin','unpin','prune','purge','untrash','evict'}) or (
                a['operation'] == b['operation'] == 'archive'):
            return 'resource'
    if a['target'] and b['target']:
        x, y = Path(a['target']), Path(b['target'])
        if x.is_relative_to(y) or y.is_relative_to(x):
            if ops.intersection({'restore','evict'}) or ops == {'archive'}:
                return 'path'
    if set(a['guards']).intersection(b['guards']):
        return 'producer'


def attempt(stream, mode=fcntl.LOCK_EX):
    try:
        fcntl.flock(stream, mode | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def admit(root, request, legacy, lease):
    # Every live process holds its own file open under flock. A crash releases
    # that lock even if the file survives. Never infer ownership from a PID.
    with (root/'gate').open('a') as gate:
        if not attempt(gate):
            return dict(scope='admission')
        for name in root.glob('*.active'):
            try:
                stream = name.open('r+b')
            except FileNotFoundError:
                continue
            with stream:
                if attempt(stream):
                    name.unlink(missing_ok=True)
                    continue
                other = decode(stream.read())
                scope = conflict(request, other)
                if scope:
                    return dict(scope=scope, pid=other['pid'], operation=other['operation'])
        # 0.4.0 holds this exclusively for every command.
        if not attempt(legacy, fcntl.LOCK_EX if request['maintenance'] else fcntl.LOCK_SH):
            return dict(scope='legacy')
        with lease.open('xb') as out:
            check(attempt(out), 'IO_ERROR')
            out.write(encode(request))
            out.flush()
            return os.dup(out.fileno())


@contextmanager
def acquire(engine, args):
    root = engine.data/'locks'
    root.mkdir(mode=0o700, exist_ok=True)
    lease = root/(uuid.uuid4().hex+'.active')
    request = plan(engine, args)
    start = time.monotonic()
    timeout = getattr(args, 'lock_timeout', 10)
    delay = 0.025
    attempts = 0
    with (engine.data/'lock').open('a') as legacy:
        while True:
            attempts += 1
            result = admit(root, request, legacy, lease)
            elapsed = time.monotonic() - start
            engine.r.update(lock_attempts=attempts, lock_wait_seconds=round(elapsed, 4))
            if isinstance(result, int):
                break
            if elapsed >= timeout:
                engine.r.update(lock_conflict=result, next_action='retry later or increase --lock-timeout')
                raise Failure('BUSY')
            time.sleep(min(timeout-elapsed, random.uniform(delay/2, delay)))
            delay = min(delay*2, 0.4)
        try:
            # A Ref or transaction may have been replaced while we waited.
            check(request == plan(engine, args), 'SOURCE_CHANGED')
            yield
        finally:
            os.close(result)
            lease.unlink(missing_ok=True)
