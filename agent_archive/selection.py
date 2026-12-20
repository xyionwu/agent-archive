"""Flat file sets with an optional, retained producer commit."""
from contextlib import contextmanager, ExitStack
import fcntl
import json
import os
import re

from . import database
from .fs import (Failure, check, digest, exists, move, path, read_file, safe_name,
                 sync, transfer)
from .projects import unique
from .snapshot import read_ref


def names_ok(names):
    check(0 < len(names) <= 256 and len({safe_name(n) for n in names}) == len(names),
          'INVALID_SELECTION')


def commit(root):
    p = root/'commit.json'
    check(database.regular(p).st_size <= 1024*1024, 'INVALID_COMMIT')
    with read_file(p) as f:
        raw = f.read(1024*1024+1)
    try:
        doc = json.loads(raw, object_pairs_hook=unique)
        entries = doc['files']
        check(isinstance(entries,dict) and 'commit.json' not in entries, 'INVALID_COMMIT')
        names_ok(entries)
        for size,sha in entries.values():
            check(type(size) is int and size >= 0 and re.fullmatch('[0-9a-f]{64}',sha),
                  'INVALID_COMMIT')
        if 'shard' in doc and root.name.isdecimal():
            check(doc['shard']==int(root.name),'INVALID_COMMIT')
        return digest(raw), entries
    except (KeyError,ValueError,TypeError):
        raise Failure('INVALID_COMMIT') from None


def describe(root, names=None):
    check(root.is_dir(),'INVALID_SELECTION')
    data = dict(type='selection',files={})
    if names is None:
        data['commit_sha256'], expected = commit(root)
        names = list(expected)
    else:
        names_ok(names)
    for name in names:
        p = root/name
        database.regular(p)
        with read_file(p) as f:
            sha,size = transfer(f)
        if 'commit_sha256' in data:
            check([size,sha] == expected[name], 'COMMIT_MISMATCH')
        data['files'][name] = sha
    return data


def status(root,result):
    sha, entries = commit(root)
    missing = [n for n in entries if not exists(root/n)]
    if not missing:
        describe(root)
        result.update(state='LOCAL',file_count=len(entries))
        return
    ref = root.with_name(root.name+'.archive-ref')
    state = 'PARTIAL'
    if len(missing)==len(entries) and exists(ref):
        record = read_ref(ref)
        payload = record.get('payload',{})
        if (payload.get('commit_sha256')==sha and
                payload.get('files')=={n:x[1] for n,x in entries.items()}):
            state = 'ARCHIVED'
            result.update(archive_id=record['archive_id'],ref_path=str(ref))
    result.update(state=state,missing=missing,next_action='restore and recheck before reuse')
    raise Failure('RESTORE_REQUIRED' if state=='ARCHIVED' else 'SHARD_INCOMPLETE')


@contextmanager
def locks(paths):
    with ExitStack() as stack:
        for p in sorted(paths):
            database.regular(path(p))
            stream = stack.enter_context(read_file(p))
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Failure('PRODUCER_BUSY') from None
        yield


def merge(stage, dest, data):
    # All bytes have been downloaded and verified. Never overwrite a producer's
    # files, even when the target changes between preflight and publication.
    names = data['files']
    check(set(p.name for p in stage.iterdir())==set(names), 'VERIFY_FAILED')
    if 'commit_sha256' in data:
        check(commit(dest)[0]==data['commit_sha256'],'COMMIT_MISMATCH')
    check(all(not exists(dest/n) for n in names),'TARGET_EXISTS')
    stage.chmod(0o700)
    moved = {}
    try:
        for name in names:
            st = (stage/name).lstat()
            move(stage/name,dest/name)
            moved[name] = st
        if 'commit_sha256' in data:
            check(commit(dest)[0]==data['commit_sha256'],'COMMIT_MISMATCH')
        for n,sha in names.items():
            check(database.file_sha(dest/n)==sha,'VERIFY_FAILED')
        sync(dest)
    except Exception:
        for n,st in moved.items():
            if exists(dest/n) and os.path.samestat(st,(dest/n).lstat()) and database.file_sha(dest/n)==names[n]:
                move(dest/n,stage/n)
        raise
