import ctypes
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unicodedata
from contextlib import contextmanager

LIB = ctypes.CDLL(None, use_errno=True)
MAC = sys.platform == 'darwin'
CHUNK = 1024 * 1024


class Failure(Exception):
    pass


def check(value, code='VERIFY_FAILED'):
    if not value:
        raise Failure(code)


def encode(obj):
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                       allow_nan=False) + '\n').encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def decode(data):
    try:
        obj = json.loads(data)
        check(isinstance(obj, dict) and encode(obj) == data)
        return obj
    except (ValueError, UnicodeError):
        raise Failure('VERIFY_FAILED') from None


def path(value):
    expanded = Path(value).expanduser()
    p = Path(os.path.abspath(expanded))
    if MAC and p.parts[1:2] in [('var',),('tmp',)]:
        p = Path('/private') / p.relative_to('/')
    check('..' not in Path(value).parts and p.resolve() == p, 'POLICY_DENIED')
    return p


def exists(p):
    return os.path.lexists(p)


def sync(parent):
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def move(src, dst):
    args = os.fsencode(src), os.fsencode(dst)
    result = LIB.renamex_np(*args, 4) if MAC else LIB.renameat2(-100, args[0], -100, args[1], 1)
    if result:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    sync(dst.parent)


@contextmanager
def atomic(dst, replace=False, staging=None):
    with tempfile.NamedTemporaryFile(dir=staging or dst.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            yield out
            out.flush()
            os.fsync(out.fileno())
            out.close()
            if replace:
                os.replace(temp, dst)
                sync(dst.parent)
            else:
                move(temp, dst)
        finally:
            temp.unlink(missing_ok=True)


def write(dst, data, replace=False):
    with atomic(dst, replace) as out:
        out.write(data)


def safe_name(name, sqlite=False):
    n = unicodedata.normalize('NFD', name.casefold())
    if sqlite:
        check(n.endswith(('.sqlite','.sqlite3','.db')), 'POLICY_DENIED')
        safe_name(n.rsplit('.',1)[0])
        return n
    check(n not in ('', '.', '..', '.git', '.aws', '.ssh', '.gnupg', '.config',
                    '.kube', '.codex', '.netrc', '.env', 'credentials', 'id_rsa',
                    'id_ed25519', 'running', '.running', '.agent-archive',
                    '.agent-archive.yaml', 'credentials.env')
          and not n.startswith(('.env.', '.archive-', '.git/', '.ossutilconfig'))
          and not n.endswith(('.archive-ref', '.db', '.sqlite', '.sqlite3', '-wal',
                              '-shm', '-journal', '.pid', '.lock', '.pem', '.key', '.p12'))
          and '/' not in n and '\\' not in n and '\0' not in n, 'POLICY_DENIED')
    return n


def metadata(p, st, device):
    check(st.st_dev == device and not st.st_mode & 0o7000
          and (stat.S_ISDIR(st.st_mode) or
               (stat.S_ISREG(st.st_mode) and st.st_nlink == 1)), 'UNSUPPORTED_ENTRY')
    if MAC:
        raw = os.fsencode(p)
        names = ctypes.create_string_buffer(4096)
        n = LIB.listxattr(raw, names, len(names), 1)
        check(n >= 0 and names.raw[:n] in (b'', b'com.apple.provenance\0')
              and not st.st_flags, 'UNSUPPORTED_ENTRY')
        LIB.acl_get_file.restype = ctypes.c_void_p
        acl = LIB.acl_get_file(raw, 256)
        if acl:
            try:
                entry = ctypes.c_void_p()
                check(LIB.acl_get_entry(ctypes.c_void_p(acl), 0, ctypes.byref(entry)) != 0,
                      'UNSUPPORTED_ENTRY')
            finally:
                LIB.acl_free(ctypes.c_void_p(acl))
        else:
            check(ctypes.get_errno() == 2, 'UNSUPPORTED_ENTRY')
    else:
        check(not os.listxattr(p, follow_symlinks=False), 'UNSUPPORTED_ENTRY')


def transfer(stream, out=None):
    h = hashlib.sha256()
    size = 0
    while block := stream.read(CHUNK):
        size += len(block)
        h.update(block)
        if out:
            out.write(block)
    return h.hexdigest(), size


def read_file(p):
    return os.fdopen(os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb')


def walk(root, selected=None):
    device = root.lstat().st_dev
    if sys.platform.startswith('linux'):
        # Bind mounts may share st_dev with the source.
        with open('/proc/self/mountinfo','rb') as mounts:
            for line in mounts:
                mount = line.split()[4]
                for char in (32,9,10,92):
                    mount = mount.replace(f'\\{char:03o}'.encode(),bytes([char]))
                check(not Path(os.fsdecode(mount)).is_relative_to(root), 'UNSUPPORTED_ENTRY')
    number = 0

    def visit(p):
        nonlocal number
        st = p.lstat()
        metadata(p, st, device)
        directory = stat.S_ISDIR(st.st_mode)
        item = dict(path=str(p.relative_to(root)), kind='directory' if directory else 'file',
                    mode=st.st_mode & 0o777, mtime_ns=st.st_mtime_ns, size=0)
        if directory:
            yield item, st
            children = ([p/name for name in selected] if selected and p == root else p.iterdir())
            children = sorted(children, key=lambda c: safe_name(c.name))
            last = None
            for child in children:
                key = safe_name(child.name)
                check(key != last, 'UNSUPPORTED_ENTRY')
                last = key
                yield from visit(child)
        else:
            number += 1
            with read_file(p) as f:
                sha, size = transfer(f)
            item.update(size=size, sha256=sha, key=f'objects/{number:08d}')
            yield item, st
        after = p.lstat()
        check(os.path.samestat(st, after) and st.st_ctime_ns == after.st_ctime_ns,
              'SOURCE_CHANGED')
    yield from visit(root)


def identity(h, item, st):
    h.update(encode([item, st.st_dev, st.st_ino,
                     st.st_ctime_ns if item['path'] != '.' else None]))


def scan(root, out=None, limit=None, selected=None):
    h = hashlib.sha256()
    total = count = allocated = 0
    for item, st in walk(root, selected):
        if selected and item['path'] != '.':
            check(item['kind'] == 'file' and item['sha256'] == selected[item['path']],
                  'SOURCE_CHANGED')
        if item['path'] == '.':
            kind = item['kind']
        count += item['kind'] == 'file'
        allocated += st.st_blocks * 512
        total += item['size']
        identity(h, item, st)
        if out:
            line = encode(item)
            check(out.tell() + len(line) <= limit, 'QUOTA_EXCEEDED')
            out.write(line)
    return dict(logical_bytes=total, file_count=count, kind=kind,
                allocated_bytes=allocated, fingerprint=h.hexdigest())


class Local:
    def __init__(self, spec):
        check(Path(spec['root']).expanduser().is_absolute(), 'CONFIG_INVALID')
        self.root = path(spec['root'])
        check(self.root.is_dir(), 'CONFIG_INVALID')
        self.sid = digest(encode(['local', str(self.root)]))

    def put(self, key, stream, size):
        dest = path(self.root / key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Never expose temporary files to a concurrent history reader.
        with atomic(dest, staging=dest.parent.parent if dest.parent.name == 'events' else None) as out:
            _, n = transfer(stream, out)
            check(n == size, 'SOURCE_CHANGED')

    def get(self, key):
        return read_file(path(self.root / key))

    def event_keys(self, prefix):
        return sorted(prefix + p.name for p in path(self.root / prefix).glob('*'))

    def check_events(self):
        pass  # Local.put uses an exclusive atomic rename.

    def remove(self, key):
        obj = path(self.root / key)
        if exists(obj):
            check(obj.is_file() and obj.stat().st_nlink == 1, 'UNSUPPORTED_ENTRY')
            obj.unlink()
            sync(obj.parent)

    def ids(self):
        for p in path(self.root / 'v1/archives').glob('*/COMMITTED'):
            yield p.parent.name
