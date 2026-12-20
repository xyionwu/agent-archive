"""Synthetic policy acceptance only, in a new OSS prefix. Keep all remote objects."""
import os
from pathlib import Path
import sys
import uuid
from agent_archive.credentials import profile
from agent_archive.fs import check
from agent_archive.oss import OSS
from test_ownership import Ownership


def run():
    spec = dict(type='oss',bucket=sys.argv[1],prefix='agent-archive/smoke/'+uuid.uuid4().hex+'/',
                credential_profile='ARCHIVE_OSS')
    print('prefix',spec['prefix'],flush=True)
    values = profile(Path.home()/'.config/agent-archive/credentials.env','ARCHIVE_OSS')
    for suffix,value in zip(('ACCESS_KEY_ID','ACCESS_KEY_SECRET','ENDPOINT'),values):
        os.environ['ARCHIVE_OSS_'+suffix] = value
    store = OSS(spec)
    store.check_release()
    check(not store.event_keys(''))
    case = Ownership()
    try:
        case.setUp()
        case.setup_project(spec,store.sid)
        ids=case.roundtrip()
        print('backup, adoption and selection cleanup passed',*ids,flush=True)
        case.env['XDG_DATA_HOME']+='fresh'
        check(case.cli('reindex','--backend','local')['count']==2)
        for i,aid in enumerate(ids):
            case.cli('restore',aid,'--to',case.work/str(i))
        check((case.work/'0').read_bytes()==b'docker fixture')
        check({p.name for p in (case.work/'1').iterdir()}=={'manifest.json','qc-internal.zip','SHA256SUMS'})
        print('cold restore passed; objects retained',len(store.event_keys('')))
    finally:
        case.doCleanups()


if __name__=='__main__':
    try:
        run()
    except Exception as exc:
        sys.exit(type(exc).__name__)
