"""Opt in. Only retire version 1 of a newly generated synthetic resource."""
import os
from pathlib import Path
import re
import sys
import time
import uuid

from agent_archive.fs import check, Failure
from agent_archive.oss import OSS
from test_resources import Versions


def main():
    envfile, bucket = sys.argv[1:]
    names = {'OSS_ACCESS_KEY_ID', 'OSS_ACCESS_KEY_SECRET', 'OSS_ENDPOINT'}
    values = {}
    for line in Path(envfile).read_text().splitlines():
        key, sep, val = line.strip().removeprefix('export ').partition('=')
        if sep and key in names:
            values[key] = val.strip().strip("'\"")
    check(names == values.keys())
    os.environ.update(values)
    run = uuid.uuid4().hex
    spec = dict(type='oss', bucket=bucket, prefix='agent-archive/smoke/'+run+'/')
    print('prefix', spec['prefix'], flush=True)
    store = OSS(spec)
    store.check_events()
    check(not store.event_keys(''))
    t = Versions()
    try:
        t.setUp()
        t.route['allow_evict'] = False
        t.configure(spec, store.sid)
        t.rule['trash_seconds'] = 3
        t.save()
        ids = []
        for i in range(3):
            ids.append(t.add('fixture-'+run+'-'+str(i)))
            print('version', i+1, ids[-1], flush=True)
        a, b, c = ids
        check(t.cli('history',t.rid)['current'] == c)
        t.cli('pin',a)
        check(not t.cli('prune',t.rid)['count'])
        t.cli('unpin',a)
        check(t.cli('prune',t.rid,'--dry-run')['count'] == 1)
        check(t.cli('prune',t.rid)['count'] == 1)
        t.env['XDG_DATA_HOME'] += 'clean'
        check(t.cli('reindex','--backend','local')['count'] == 3)
        check({r['archive_id'] for r in t.cli('list')['items']} == {b,c})
        t.cli('untrash',a)
        t.cli('restore',a,'--to',t.work/'first')
        check((t.work/'first/data').read_text() == 'fixture-'+run+'-0')
        print('pin, dry-run, reindex, undo and restore passed', flush=True)
        check(t.cli('prune',t.rid)['count'] == 1)
        t.cli('purge',t.rid,error='POLICY_DENIED')
        trash = t.cli('trash',t.rid)['items']
        check([row['archive_id'] for row in trash] == [a])
        time.sleep(max(0,trash[0]['until']-time.time()+0.2))
        t.env.pop('AGENT_ARCHIVE_MANAGER_TOKEN')
        t.env['AGENT_ARCHIVE_MAINTENANCE_TOKEN'] = t.admin
        plan = t.cli('purge',t.rid,'--dry-run')
        check([row['archive_id'] for row in plan['items'] if row['eligible']] == [a])
        keys = set(store.event_keys('v1/archives/'))
        expected = {'v1/archives/'+a+'/'+key for key in (
            'COMMITTED','inventory.jsonl','objects/00000001','objects/00000002')}
        check(expected <= keys)
        print('purge approved fixture only', a, flush=True)
        check(t.cli('purge',t.rid)['count'] == 1)
        check(set(store.event_keys('v1/archives/')) == keys - expected)
        check(t.cli('purge',t.rid)['count'] == 0)
        t.env['XDG_DATA_HOME'] += 'again'
        check(t.cli('reindex','--backend','local')['count'] == 2)
        for aid in (b,c):
            t.cli('verify',aid)
        t.cli('restore',c,'--to',t.work/'latest')
        check((t.work/'latest/data').read_text() == 'fixture-'+run+'-2')
        print('states', [r['state'] for r in t.cli('history',t.rid)['items']],
              'remaining objects',len(store.event_keys('')),flush=True)
    finally:
        t.doCleanups()


if __name__ == '__main__':
    try:
        main()
    except Failure as exc:
        sys.exit(str(exc))
    except AssertionError as exc:
        print(re.findall(r'"(?:error_code|state|operation|archive_id)": "([A-Za-z0-9_]+)"',str(exc)))
        sys.exit('SMOKE_FAILED')
    except Exception as exc:
        sys.exit(type(exc).__name__)
