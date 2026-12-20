"""Opt-in acceptance: fresh synthetic OSS namespace. No remote deletion."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import uuid

from agent_archive.credentials import profile
from agent_archive.fs import check, Failure
from agent_archive.oss import OSS
from test_production import Production, shard, sha, create_db


def run():
    values = profile(Path.home()/'.config/agent-archive/credentials.env','ARCHIVE_OSS')
    spec = dict(type='oss',bucket=sys.argv[1],prefix='agent-archive/smoke/'+uuid.uuid4().hex+'/',
                credential_profile='ARCHIVE_OSS')
    print('prefix',spec['prefix'],flush=True)
    for suffix,value in zip(('ACCESS_KEY_ID','ACCESS_KEY_SECRET','ENDPOINT'),values):
        os.environ['ARCHIVE_OSS_'+suffix] = value
    store = OSS(spec)
    store.check_release()
    check(not store.event_keys(''))
    t = Production()
    try:
        t.setUp()
        t.config['backends']={'local':spec}
        t.config['release_scope']='release.json'
        s=t.work/'000'
        original=shard(s)
        exact=t.work/'exact.sqlite'
        live=t.work/'live.db'
        create_db(exact)
        create_db(live)
        checksum=sha(exact)
        entries={str(s):dict(type='selection',commit_sha256=sha(s/'commit.json'),
                    files={n:sha(s/n) for n in original if n!='commit.json'}),
                 str(exact):dict(type='sqlite-exact',sha256=checksum)}
        scope=t.cfg.parent/'release.json'
        scope.write_text(json.dumps(dict(version=1,storage_id=store.sid,entries=entries)))
        scope.chmod(0o600)
        t.save()
        check('EVICTION_DISABLED' in t.cli('inspect',t.src)['blockers'])
        ids=[]
        for p,opts in [(s,['--from-commit']),(exact,['--sqlite','exact'])]:
            result=t.cli('archive',p,*opts,'--reason','synthetic acceptance')
            aid=result['archive_id']
            ids.append(aid)
            print(p.name,aid,'uploaded',result['upload_bytes'],flush=True)
            t.cli('evict',aid,'--dry-run')
            flags=['--consumers-guarded'] if p==s else []
            check(t.cli('evict',aid,'--sealed',*flags)['state']=='EVICTED')
            if p==s:
                check([q.name for q in s.iterdir()]==['commit.json'])
                t.cli('shard-status',s,error='RESTORE_REQUIRED')
            else:
                check(not p.exists())
            t.cli('restore',str(p)+'.archive-ref')
            if p==s:
                check(original=={q.name:q.read_bytes() for q in s.iterdir()})
            else:
                check(sha(p)==checksum)
            print('eviction and restore verified',flush=True)
        with closing(sqlite3.connect(live)) as db:
            db.execute('pragma journal_mode=wal')
            db.execute("insert into t values(2,'committed')")
            db.commit()
            aid=t.cli('archive',live,'--sqlite','online','--reason','WAL acceptance')['archive_id']
            ids.append(aid)
            print('WAL',aid,flush=True)
            db.execute("insert into t values(3,'after snapshot')")
            db.commit()
            t.cli('evict',aid,'--sealed',error='EVICTION_DISABLED')
            check(db.execute('select count(*) from t').fetchone()==(3,))
        t.env['XDG_DATA_HOME']+='fresh'
        check(t.cli('reindex','--backend','local')['count']==3)
        for i,aid in enumerate(ids):
            dst=t.work/('cold'+str(i)+('.sqlite' if i else ''))
            t.cli('restore',aid,'--to',dst)
            if i==0:
                check({q.name:q.read_bytes() for q in dst.iterdir()}==
                      {k:v for k,v in original.items() if k!='commit.json'})
            elif i==1:
                check(sha(dst)==checksum)
            else:
                with closing(sqlite3.connect(dst)) as db:
                    check(db.execute('select count(*) from t').fetchone()==(2,))
        print('clean restore passed; objects',len(store.event_keys('')),flush=True)
    finally:
        t.doCleanups()


if __name__=='__main__':
    try:
        run()
    except Failure as exc:
        sys.exit(str(exc))
    except AssertionError as exc:
        print(re.findall(r'"(?:error_code|state|operation|archive_id)": "([A-Za-z0-9_]+)"',str(exc)))
        sys.exit('SMOKE_FAILED')
    except Exception as exc:
        sys.exit(type(exc).__name__)
