"""Opt-in. Write synthetic data only to a fresh prefix, retain all remote objects."""
import io
import json
import os
from pathlib import Path
import sys
import uuid

from agent_archive.fs import Failure, check
from agent_archive.oss import OSS
from test_archive import Archive, tree


def run():
    envfile, bucket = sys.argv[1:]
    names = {'OSS_ACCESS_KEY_ID','OSS_ACCESS_KEY_SECRET','OSS_ENDPOINT'}
    values = {}
    for line in Path(envfile).read_text().splitlines():
        name,sep,value = line.strip().removeprefix('export ').partition('=')
        if sep and name in names:
            values[name] = value.strip().strip("'\"")
    check(names==values.keys(),'CREDENTIALS_MISSING')
    os.environ.update(values)
    spec = dict(type='oss',bucket=bucket,prefix='agent-archive/smoke/'+uuid.uuid4().hex+'/')
    print(json.dumps(spec),flush=True)
    store = OSS(spec)
    version = store.put('probe',io.BytesIO(b'first'),5)
    try:
        store.put('probe',io.BytesIO(b'other'),5)
        check(version,'CONDITION_IGNORED')
    except Failure as exc:
        if str(exc)!='OBJECT_EXISTS':
            raise
        print('conditional conflict confirmed')
    with store.get('probe',version) as f:
        check(f.read()==b'first')
    print('version pinned' if version else 'no version ID returned',flush=True)
    fixture = Archive()
    try:
        fixture.setUp()
        fixture.route.update(backend='smoke',allow_evict=False)
        fixture.config['backends']={'smoke':spec}
        fixture.save()
        (fixture.src/'large').write_bytes(os.urandom(2**20+17))
        expected = tree(fixture.src)
        result = fixture.archive()
        print(json.dumps({k:result[k] for k in ('archive_id','state','logical_bytes',
              'upload_bytes','download_bytes','elapsed_seconds','peak_staging_bytes')}),flush=True)
        fixture.cli('verify',fixture.id)
        fixture.src.rename(fixture.base/'preserved')
        fixture.env['XDG_DATA_HOME']+='2'
        fixture.cli('restore',fixture.ref)
        check(tree(fixture.src)==expected)
        fixture.ref.unlink()
        fixture.env['XDG_DATA_HOME']+='3'
        check(fixture.cli('reindex','--backend','smoke')['count']==1)
        result = fixture.cli('restore',fixture.id,'--to',fixture.work/'copy')
        check(tree(fixture.work/'copy')==expected)
        print('verified Ref and clean reindex+ID',result['elapsed_seconds'])
    finally:
        fixture.doCleanups()


if __name__=='__main__':
    try:
        run()
    except Failure as exc:
        sys.exit(str(exc))
    except AssertionError as exc:
        # CLI JSON is sanitized, never print arbitrary SDK exception bodies.
        import re
        print(re.findall(r'"(?:error_code|state|operation|archive_id)": "([A-Za-z0-9_]+)"',str(exc)))
        print(re.findall(r'"(?:upload_bytes|download_bytes|elapsed_seconds)": ([0-9.]+)',str(exc)))
        sys.exit('SMOKE_FAILED')
    except Exception as exc:
        sys.exit(type(exc).__name__)
