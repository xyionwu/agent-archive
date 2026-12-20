import hashlib
import os
import tempfile

from .fs import check, decode, encode, identity, metadata, path, read_file, sync, transfer, walk


def cleanup(root, fingerprint, limit, transition, result):
    # Build a reverse traversal on disk. Never derive deletions from a fresh listing.
    with tempfile.TemporaryFile() as plan:
        h = hashlib.sha256()
        for item, st in walk(root):
            identity(h, item, st)
            line = encode(dict(item=item, dev=st.st_dev, ino=st.st_ino, ctime=st.st_ctime_ns))
            check(plan.tell()+len(line)+8 <= limit, 'QUOTA_EXCEEDED')
            plan.write(line)
            plan.write(len(line).to_bytes(8,'big'))
        check(h.hexdigest()==fingerprint,'SOURCE_CHANGED')
        end = plan.tell()
        result['peak_staging_bytes'] = max(end,result['peak_staging_bytes'])
        transition('CLEANING')
        while end:
            plan.seek(end-8)
            length = int.from_bytes(plan.read(8),'big')
            end -= length+8
            plan.seek(end)
            row = decode(plan.read(length))
            item = row['item']
            p = path(root/item['path'])
            st = p.lstat()
            metadata(p, st, row['dev'])
            check(st.st_ino==row['ino'], 'SOURCE_CHANGED')
            if item['kind']=='file':
                check(st.st_ctime_ns==row['ctime'],'SOURCE_CHANGED')
                with read_file(p) as f:
                    check(transfer(f)==(item['sha256'],item['size']), 'SOURCE_CHANGED')
                after = p.lstat()
                check(os.path.samestat(st,after) and after.st_ctime_ns==st.st_ctime_ns,
                      'SOURCE_CHANGED')
                p.unlink()
            else:
                p.rmdir()
            sync(p.parent)
