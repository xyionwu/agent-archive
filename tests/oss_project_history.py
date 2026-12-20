"""Only synthetic project data. Preserve all remote objects for audit."""
import os
from pathlib import Path
import sys
import uuid

from agent_archive.credentials import profile
from agent_archive.fs import check
from agent_archive.oss import OSS
from test_project_history import ProjectHistory
from test_production import sha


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
    case = ProjectHistory()
    try:
        case.setUp()
        case.configure(spec,store.sid)
        ids=case.exercise()
        print('project cleanup and restore passed',*ids,flush=True)
        case.env['XDG_DATA_HOME']+='fresh'
        check(case.cli('reindex','--backend','local')['count']==3)
        for aid,name in zip(ids,['new.zip','new.tar','new.sqlite']):
            case.cli('restore',aid,'--to',case.work/name)
        check((case.work/'new.zip').read_bytes()==(case.work/'new.tar').read_bytes()==b'historical fixture')
        check(sha(case.work/'new.sqlite')==sha(case.project/'different/run42/archive.sqlite'))
        print('cold restore passed; retained objects',len(store.event_keys('')))
    finally:
        case.doCleanups()


if __name__=='__main__':
    try:
        run()
    except Exception as exc:
        sys.exit(type(exc).__name__)
