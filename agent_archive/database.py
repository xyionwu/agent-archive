"""The live backup path never conveys authority to delete the source."""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import time

from .fs import Failure, check, digest, encode, exists, metadata, read_file, transfer

SUFFIXES = ('-journal','-wal','-shm')


def idle(files, allowed=()):
    # Include our own open descriptors as a positive control for the process scan.
    from contextlib import ExitStack
    tool = '/usr/sbin/lsof' if sys.platform == 'darwin' else shutil.which('lsof')
    check(tool, 'OCCUPANCY_UNKNOWN')
    with ExitStack() as stack:
        for p in files:
            stack.enter_context(read_file(p))
        try:
            r = subprocess.run([tool,'-nP','-t','--',*files], capture_output=True, timeout=30)
            pids = set(map(int, r.stdout.split()))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise Failure('OCCUPANCY_UNKNOWN') from None
        check(r.returncode == 0 and os.getpid() in pids and not r.stderr, 'OCCUPANCY_UNKNOWN')
        check(not pids.difference({os.getpid(), *allowed}), 'SOURCE_BUSY')


def regular(p):
    st = p.lstat()
    check(stat.S_ISREG(st.st_mode), 'UNSUPPORTED_ENTRY')
    metadata(p, st, p.parent.stat().st_dev)
    return st


def file_sha(p):
    with read_file(p) as f:
        return transfer(f)[0]


def stamp(p):
    st = regular(p)
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def companions(p):
    return {s:p.with_name(p.name+s) for s in SUFFIXES if exists(p.with_name(p.name+s))}


def stopped(p):
    others = companions(p)
    check('-journal' not in others, 'SQLITE_JOURNAL')
    sides = {}
    for suffix, child in others.items():
        st = regular(child)
        check(suffix != '-wal' or st.st_size == 0, 'SQLITE_WAL_PENDING')
        check(st.st_size <= 64*1024**2, 'SQLITE_SIDECAR')
        sides[suffix] = dict(stamp=stamp(child), sha256=file_sha(child))
    return dict(main=stamp(p), sides=sides)


# POSIX locks are process-scoped. A separate process holds SQLite's locking
# range even while the parent opens and closes the file for hashing.
_LOCK = """
import os,sys,fcntl
fd=os.open(sys.argv[1],os.O_RDWR|os.O_NOFOLLOW)
fcntl.lockf(fd,fcntl.LOCK_EX|fcntl.LOCK_NB,512,0x40000000)
st=os.fstat(fd)
print(st.st_dev,st.st_ino,flush=True)
sys.stdin.buffer.read(1)
"""


@contextmanager
def exclusive(p):
    initial = stopped(p)
    files = [p,*companions(p).values()]
    idle(files)
    with subprocess.Popen([sys.executable,'-I','-c',_LOCK,str(p)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE,stderr=subprocess.DEVNULL) as child:
        try:
            check(list(map(int,child.stdout.readline().split())) == initial['main'][:2],
                  'SQLITE_LOCK_FAILED')
            def validate():
                check(child.poll() is None and stopped(p)==initial,'SOURCE_CHANGED')
                idle(files,(child.pid,))
            validate()
            yield initial, validate, child
        finally:
            child.stdin.close()


def integrity(p):
    try:
        with closing(sqlite3.connect(p.as_uri()+'?mode=ro&immutable=1',uri=True)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA query_only=ON')
            check(db.execute('PRAGMA integrity_check').fetchone() == ('ok',), 'SQLITE_INTEGRITY')
            check(db.execute('PRAGMA foreign_key_check').fetchone() is None, 'SQLITE_FOREIGN_KEY')
            schema = db.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name').fetchall()
            return dict(schema_sha256=digest(encode(schema)),
                        user_version=db.execute('PRAGMA user_version').fetchone()[0],
                        application_id=db.execute('PRAGMA application_id').fetchone()[0])
    except sqlite3.Error:
        raise Failure('SQLITE_INTEGRITY') from None


def backup(src, dst):
    size = regular(src).st_size
    for side in companions(src).values():
        size += regular(side).st_size
    check(shutil.disk_usage(dst.parent).free > size, 'NO_SPACE')
    deadline = time.monotonic()+600
    def progress(status, remaining, pages):
        check(time.monotonic()<deadline,'SQLITE_BACKUP_TIMEOUT')
    try:
        with closing(sqlite3.connect(src.as_uri()+'?mode=ro',uri=True,timeout=5)) as live:
            live.execute('PRAGMA trusted_schema=OFF')
            live.execute('PRAGMA query_only=ON')
            with closing(sqlite3.connect(dst)) as out:
                live.backup(out,pages=256,progress=progress,sleep=0.05)
                check(out.execute('PRAGMA journal_mode=DELETE').fetchone()==('delete',),
                      'SQLITE_BACKUP_FAILED')
        check(not companions(dst),'SQLITE_BACKUP_FAILED')
        dst.chmod(0o600)
    except sqlite3.Error:
        raise Failure('SQLITE_BACKUP_FAILED') from None


def describe(p, mode):
    regular(p)
    with read_file(p) as f:
        check(f.read(16) == b'SQLite format 3\x00','SQLITE_INTEGRITY')
    return dict(type='sqlite-'+mode, sha256=file_sha(p), checks=integrity(p))
