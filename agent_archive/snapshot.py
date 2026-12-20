import hashlib
import io
import os
import re
import shutil
import tempfile

from .fs import (check, decode, digest, encode, read_file, safe_name,
                 scan, sync, transfer)

ID = re.compile(r'arc_[a-f0-9]{32}')
METHOD = 'full_readback_sha256'
RESOURCE = re.compile(r'res_[a-z0-9][a-z0-9_-]{0,62}')


def valid_id(value):
    check(isinstance(value, str) and ID.fullmatch(value), 'INVALID_ID')
    return value


def read_ref(p):
    check(p.is_file() and not p.is_symlink() and p.stat().st_size <= 65536, 'INVALID_REF')
    ref = decode(p.read_bytes())
    valid_id(ref['archive_id'])
    validate_payload(ref)
    check(p.name in (ref['original_name']+'.archive-ref',
                     ref['original_name']+'.'+ref['archive_id']+'.archive-ref'), 'INVALID_REF')
    return ref


def validate_payload(m):
    data = m.get('payload', {})
    kind = data.get('type')
    if 'payload' in m:
        check(kind in ('selection','sqlite-exact','sqlite-online'))
        if kind == 'selection':
            files = data['files']
            check(m['kind']=='directory' and 0 < len(files) == m['file_count']
                  and len({safe_name(n) for n in files}) == len(files))
            check(all(re.fullmatch('[a-f0-9]{64}', sha) for sha in files.values()))
        else:
            check(m['kind']=='file' and m['file_count']==1
                  and re.fullmatch('[a-f0-9]{64}',data['sha256']))
    safe_name(m['original_name'], kind in ('sqlite-exact','sqlite-online'))


def ref_for(m):
    keys = {'version','archive_id','backend','storage_id','original_name','kind',
            'logical_bytes','file_count','project','reason','tags','created_at'}
    if 'resource_id' in m:
        check(RESOURCE.fullmatch(m['resource_id']))
        if m['supersedes'] != '':
            valid_id(m['supersedes'])
        keys.update(('resource_id','supersedes'))
    validate_payload(m)
    check(set(m)==keys | {'inventory_sha256','verification','verified','source'} |
          ({'payload'} if 'payload' in m else set()))
    check(m['kind'] in ('file','directory') and isinstance(m['tags'],list)
          and all(isinstance(tag,str) for tag in m['tags'])
          and all(type(m[k]) is int and m[k]>=0 for k in ('logical_bytes','file_count'))
          and all(isinstance(m[k],str) for k in keys-{'version','logical_bytes','file_count','tags'}))
    if 'payload' in m:
        keys.add('payload')
    return {k:m[k] for k in keys} | dict(manifest_sha256=digest(encode(m)))


def entries(stream):
    stream.seek(0)
    while line := stream.readline(65537):
        check(len(line) <= 65536)
        yield decode(line)


def set_meta(p, entry):
    os.chmod(p, entry['mode'])
    os.utime(p, ns=(entry['mtime_ns'],) * 2)


class Snapshot:
    def __init__(self, store, backend, aid, result, limit):
        self.store, self.backend = store, backend
        self.aid = valid_id(aid)
        self.prefix = f'v1/archives/{aid}/'
        self.result, self.limit = result, limit

    def small(self, key):
        with self.store.get(self.prefix + key) as f:
            data = f.read(65537)
            check(len(data) <= 65536)
            self.result['download_bytes'] += len(data)
            return decode(data)

    def put(self, key, f, size):
        version = self.store.put(self.prefix + key, f, size)
        self.result['upload_bytes'] += size
        return version

    def publish(self, key, obj):
        data = encode(obj)
        check(len(data) <= 65536, 'QUOTA_EXCEEDED')
        self.put(key, io.BytesIO(data), len(data))
        check(self.small(key) == obj)

    def manifest(self, expected=None):
        commit = self.small('COMMITTED')
        m = self.small('manifest.json')
        ref = ref_for(m)
        check(commit == dict(version=1, archive_id=self.aid,
                             manifest_sha256=ref['manifest_sha256']))
        check(m['version'] == 1 and m['archive_id'] == self.aid
              and m['backend'] == self.backend and m['storage_id'] == self.store.sid
              and m['verified'] is True and m['verification'] == METHOD)
        check(expected is None or ref == expected)
        return m

    def object(self, item, dst=None):
        key = self.prefix + item['key']
        args = [item['version_id']] if 'version_id' in item else []
        with self.store.get(key, *args) as stream:
            sha, size = transfer(stream, dst)
            self.result['download_bytes'] += size
            check(sha == item['sha256'] and size == item['size'])

    def create(self, src, fields, transition):
        with tempfile.TemporaryFile() as inv, tempfile.TemporaryFile() as final:
            selected = fields.get('payload',{}).get('files')
            info = scan(src, inv, self.limit, selected)
            self.result.update(info)
            transition('UPLOADING', fingerprint=info['fingerprint'])
            size = inv.tell()
            for item in entries(inv):
                if item['kind'] == 'file':
                    if 'sha256' in fields.get('payload',{}):
                        check(item['sha256']==fields['payload']['sha256'],'SOURCE_CHANGED')
                    with read_file(src / item['path'] if item['path'] != '.' else src) as f:
                        version = self.put(item['key'], f, item['size'])
                    if version:
                        item['version_id'] = version
                    self.object(item)
                line = encode(item)
                check(size + final.tell() + len(line) <= self.limit, 'QUOTA_EXCEEDED')
                final.write(line)
            self.result['peak_staging_bytes'] = size + final.tell()
            final.seek(0)
            sha, length = transfer(final)
            final.seek(0)
            self.put('inventory.jsonl', final, length)
            with self.store.get(self.prefix + 'inventory.jsonl') as f:
                check(transfer(f) == (sha, length))
                self.result['download_bytes'] += length
        check(scan(src, selected=selected) == info, 'SOURCE_CHANGED')
        m = dict(fields, version=1, archive_id=self.aid, backend=self.backend,
                 storage_id=self.store.sid, inventory_sha256=sha, verified=True,
                 verification=METHOD, **{k: info[k] for k in ('file_count','logical_bytes','kind')})
        self.publish('manifest.json', m)
        ref = ref_for(m)
        transition('VERIFIED', ref=ref)
        self.publish('COMMITTED', dict(version=1, archive_id=self.aid,
                                       manifest_sha256=ref['manifest_sha256']))
        transition('COMMITTED')
        return ref

    def verify(self, m, target=None):
        # Stack holds only open directory ancestors. Siblings must be strictly sorted.
        with tempfile.TemporaryFile() as inv:
            with self.store.get(self.prefix + 'inventory.jsonl') as remote:
                h = hashlib.sha256()
                while block := remote.read(1024 * 1024):
                    check(inv.tell() + len(block) <= self.limit, 'QUOTA_EXCEEDED')
                    inv.write(block)
                    h.update(block)
                check(h.hexdigest() == m['inventory_sha256'])
                self.result['peak_staging_bytes'] = inv.tell()
                self.result['download_bytes'] += inv.tell()
            if target:
                check(shutil.disk_usage(target.parent).free >= m['logical_bytes'], 'NO_SPACE')
            count = total = 0
            stack = []
            def finish():
                p, entry, _ = stack.pop()
                if target:
                    set_meta(p, entry)
                    sync(p)

            seen = False
            for item in entries(inv):
                rel = item['path']
                if not seen:
                    check(rel == '.' and item['kind'] == m['kind'])
                    seen = True
                else:
                    parts = rel.split('/')
                    name = safe_name(parts[-1])
                    while len(stack) > len(parts):
                        finish()
                    check(len(stack) == len(parts)
                          and stack[-1][1]['path'] == ('/'.join(parts[:-1]) or '.')
                          and name > stack[-1][2])
                    stack[-1][2] = name
                check(type(item['mode']) is int and 0 <= item['mode'] <= 0o777
                      and type(item['mtime_ns']) is int and type(item['size']) is int)
                dest = target / rel if target else None
                if item['kind'] == 'directory':
                    check(item['size'] == 0 and set(item)=={'path','kind','size','mode','mtime_ns'})
                    if target:
                        dest.mkdir(mode=0o700)
                    stack.append([dest, item, ''])
                else:
                    count += 1
                    data = m.get('payload',{})
                    if 'payload' in m:
                        expected = data['files'].get(rel) if data['type']=='selection' else data['sha256']
                        check(item['sha256'] == expected)
                    check(set(item)-{'version_id'}=={'path','kind','size','mode','mtime_ns','key','sha256'})
                    if 'version_id' in item:
                        check(isinstance(item['version_id'],str) and item['version_id'])
                    check(item['kind'] == 'file' and item['key'] == f'objects/{count:08d}'
                          and item['size'] >= 0)
                    total += item['size']
                    check(total <= m['logical_bytes'])
                    if target:
                        with dest.open('xb') as out:
                            self.object(item, out)
                            out.flush()
                            os.fsync(out.fileno())
                        set_meta(dest, item)
                    else:
                        self.object(item)
            while stack:
                finish()
            check(seen and count == m['file_count'] and total == m['logical_bytes'])
            if target:
                # Re-read the materialized tree before publishing it.
                from .fs import walk
                from itertools import zip_longest
                for pair, item in zip_longest(walk(target), entries(inv)):
                    check(pair and item)
                    item.pop('version_id', None)
                    check(pair[0] == item)
