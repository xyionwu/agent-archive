"""Prove rejected fixtures leave an empty prefix, then restore a retained result."""
import os
from pathlib import Path
import sys
import uuid

from agent_archive.credentials import profile
from agent_archive.fs import check
from agent_archive.oss import OSS
from test_value import Triage


def run():
    spec = dict(type='oss', bucket=sys.argv[1], prefix='agent-archive/smoke/'+uuid.uuid4().hex+'/',
                credential_profile='ARCHIVE_OSS')
    print('prefix',spec['prefix'],flush=True)
    values = profile(Path.home()/'.config/agent-archive/credentials.env','ARCHIVE_OSS')
    for suffix,value in zip(('ACCESS_KEY_ID','ACCESS_KEY_SECRET','ENDPOINT'),values):
        os.environ['ARCHIVE_OSS_'+suffix] = value
    store = OSS(spec)
    store.check_release()
    check(not store.event_keys(''))
    case = Triage()
    try:
        case.setUp()
        case.configure(spec,store.sid)
        case.negative()
        check(not store.event_keys(''))
        print('disposable, review, protected: zero objects',flush=True)
        aid=case.positive()
        print('archive and restore passed',aid,flush=True)
        case.env['XDG_DATA_HOME']+='fresh'
        check(case.cli('reindex','--backend','local')['count']==1)
        case.cli('restore',aid,'--to',case.work/'recovered.bin')
        check((case.work/'recovered.bin').read_bytes()==b'historical fixture')
        print('cold restore passed; retained objects',len(store.event_keys('')))
    finally:
        case.doCleanups()


if __name__=='__main__':
    try:
        run()
    except Exception as exc:
        sys.exit(type(exc).__name__)
