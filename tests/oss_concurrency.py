"""Opt-in real OSS overlap and cold restore. Only synthetic objects, no deletion."""
import os
from pathlib import Path
import sys
import uuid

from agent_archive.credentials import profile
from agent_archive.fs import check
from agent_archive.oss import OSS
from test_concurrency import Concurrent


def run():
    spec = dict(type='oss',bucket=sys.argv[1],prefix='agent-archive/smoke/'+uuid.uuid4().hex+'/',
                credential_profile='ARCHIVE_OSS')
    print('prefix',spec['prefix'],flush=True)
    values = profile(Path.home()/'.config/agent-archive/credentials.env','ARCHIVE_OSS')
    for suffix,value in zip(('ACCESS_KEY_ID','ACCESS_KEY_SECRET','ENDPOINT'),values):
        os.environ['ARCHIVE_OSS_'+suffix] = value
    store = OSS(spec)
    check(not store.event_keys(''))
    case = Concurrent()
    try:
        case.setUp()
        case.config['backends'] = {'local':spec}
        case.route['allow_evict'] = False
        case.save()
        case.test_overlap()
        print('overlap passed', *case.ids, flush=True)
        case.env['XDG_DATA_HOME'] += 'fresh'
        check(case.cli('reindex','--backend','local')['count'] == 2)
        case.cli('restore',case.ids[0],'--to',case.work/'cold')
        check((case.work/'cold/data').read_bytes() == b'abc')
        case.cli('restore',case.ids[1],'--to',case.work/'cold2')
        check((case.work/'cold2').read_bytes() == b'parallel')
        print('cold restore passed; retained objects',len(store.event_keys('')))
    finally:
        case.doCleanups()


if __name__ == '__main__':
    try:
        run()
    except Exception as exc:
        sys.exit(type(exc).__name__)
