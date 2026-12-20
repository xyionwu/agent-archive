import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import unittest
from contextlib import closing
from types import SimpleNamespace

from agent_archive.core import Engine
from agent_archive.fs import Failure, Local
import test_archive


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def shard(p):
    p.mkdir(parents=True)
    values = {}
    for i,name in enumerate(('ids.u32','rows.gz','terms.gz')):
        f = p/name
        f.write_bytes((name+p.name).encode()*(i+1))
        values[name] = [f.stat().st_size,sha(f)]
    (p/'commit.json').write_text(json.dumps(dict(shard=int(p.name),files=values)))
    return {f.name:f.read_bytes() for f in p.iterdir()}


def create_db(p):
    with closing(sqlite3.connect(p)) as db:
        db.executescript("create table t(id integer primary key, label text);insert into t values(1,'中文');")


class Production(unittest.TestCase):
    setUp = test_archive.Archive.setUp
    cli = test_archive.Archive.cli
    inject = test_archive.Archive.inject
    save = test_archive.Archive.save

    def configure(self,src,grant):
        self.config['release_scope']='release.json'
        self.save()
        p=self.cfg.parent/'release.json'
        p.write_text(json.dumps(dict(version=1,storage_id=Local(self.config['backends']['local']).sid,
                                     entries={str(src):grant})))
        p.chmod(0o600)

    def test_selection(self):
        s = self.src
        ref=self.ref
        (s/'other').write_text('keep')
        aid=self.cli('archive',s,'--reason','test','--select','data','--select','.hidden')['archive_id']
        self.cli('evict',aid,'--sealed')
        self.assertEqual((s/'other').read_text(),'keep')
        self.assertTrue((s/'empty').is_dir())
        self.cli('restore',ref)
        self.assertEqual((s/'data').read_bytes(),b'abc')
        for bad in ['../data','/tmp','data/','empty']:
            code='UNSUPPORTED_ENTRY' if bad=='empty' else 'POLICY_DENIED'
            self.cli('inspect',s,'--select',bad,error=code)

    def test_commit_scope_and_locks(self):
        s=self.work/'000'
        original=shard(s)
        lock=self.work/'scan.lock'
        lock.touch()
        grant=dict(type='selection',files={x:sha(s/x) for x in original if x!='commit.json'},
                   commit_sha256=sha(s/'commit.json'),locks=[str(lock)])
        self.configure(s,grant)
        aid=self.cli('archive',s,'--reason','test','--from-commit')['archive_id']
        args=['evict',aid,'--sealed','--consumers-guarded']
        self.cli(*args[:-1],error='CONSUMER_GUARD_REQUIRED')
        with lock.open('a') as f:
            fcntl.flock(f,fcntl.LOCK_EX)
            self.cli(*args,error='PRODUCER_BUSY')
        with (s/'rows.gz').open() as f:
            self.cli(*args,error='SOURCE_BUSY')
        self.cli(*args,'--dry-run')
        self.cli(*args)
        self.assertEqual(list(s.iterdir()),[s/'commit.json'])
        self.assertEqual((s/'commit.json').read_bytes(),original['commit.json'])
        self.assertEqual(self.cli('shard-status',s,error='RESTORE_REQUIRED')['state'],'ARCHIVED')
        self.cli('restore',self.work/'000.archive-ref')
        self.assertEqual(self.cli('shard-status',s)['state'],'LOCAL')
        self.assertEqual({p.name:p.read_bytes() for p in s.iterdir()},original)

    def test_interruption(self):
        s=self.work/'003'
        shard(s)
        aid=self.cli('archive',s,'--reason','test','--from-commit')['archive_id']
        self.inject("""
import agent_archive.scoped as scope
orig=scope.move
def stop(a,b):
    orig(a,b)
    os._exit(86)
scope.move=stop
""",'evict',aid,'--sealed','--consumers-guarded')
        self.cli('shard-status',s,error='SHARD_INCOMPLETE')
        self.cli('recover')
        self.cli('shard-status',s)
        self.inject("""
from agent_archive.fs import Path
orig=Path.unlink
def stop(p,*a,**kw):
    orig(p,*a,**kw)
    if p.name=='ids.u32': os._exit(86)
Path.unlink=stop
""",'evict',aid,'--sealed','--consumers-guarded')
        self.cli('recover',error='RECOVERY_REQUIRED')
        self.cli('restore',aid,'--to',self.work/'recovered')
        self.assertTrue((self.work/'recovered/terms.gz').exists())

    def test_commit_rejects(self):
        s=self.work/'001'
        shard(s)
        link=self.work/'link'
        link.hardlink_to(s/'rows.gz')
        self.cli('archive',s,'--from-commit','--reason','test',error='UNSUPPORTED_ENTRY')
        link.unlink()
        (s/'rows.gz').write_bytes(b'bad')
        self.cli('inspect',s,'--from-commit',error='COMMIT_MISMATCH')
        self.assertFalse(list(self.remote.iterdir()))

    def test_exact(self):
        p=self.work/'history.sqlite'
        create_db(p)
        before=sha(p)
        self.configure(p,dict(type='sqlite-exact',sha256=before))
        (self.work/'history.sqlite-shm').write_bytes(b'stale')
        (self.work/'history.sqlite-wal').touch()
        aid=self.cli('archive',p,'--sqlite','exact','--reason','test')['archive_id']
        result=self.cli('evict',aid,'--sealed')
        self.assertEqual(len(result['retained_sidecars']),2)
        self.assertFalse(p.exists())
        self.cli('restore',self.work/'history.sqlite.archive-ref')
        self.assertEqual(sha(p),before)
        self.assertTrue(all(Path(f).exists() for f in result['retained_sidecars']))

    def test_sqlite_changed(self):
        p=self.work/'hist.db'
        create_db(p)
        aid=self.cli('archive',p,'--sqlite','exact','--reason','test')['archive_id']
        with closing(sqlite3.connect(p)) as db:
            db.execute('insert into t values(2,"new")')
            db.commit()
        self.cli('evict',aid,'--sealed',error='SOURCE_CHANGED')
        self.assertTrue(p.exists())

    def test_live_wal(self):
        p=self.work/'live.sqlite'
        create_db(p)
        with closing(sqlite3.connect(p)) as db:
            db.execute('pragma journal_mode=wal')
            db.execute("insert into t values(2,'in wal')")
            db.commit()
            db.execute("insert into t values(3,'uncommitted')")
            self.cli('inspect',p,'--sqlite','exact',error='SQLITE_WAL_PENDING')
            aid=self.cli('archive',p,'--sqlite','online','--reason','test')['archive_id']
            db.commit()
            self.cli('evict',aid,'--sealed',error='ONLINE_BACKUP_ONLY')
            self.assertEqual(db.execute('select count(*) from t').fetchone(),(3,))
            dest=self.work/'copy.sqlite'
            self.cli('restore',aid,'--to',dest)
            with closing(sqlite3.connect(dest)) as restored:
                self.assertEqual(restored.execute('select count(*) from t').fetchone(),(2,))

    def test_database_rejections(self):
        p=self.work/'bad.sqlite'
        p.write_bytes(b'bad')
        self.cli('inspect',p,'--sqlite','exact',error='SQLITE_INTEGRITY')
        p.unlink()
        create_db(p)
        with closing(sqlite3.connect(p)) as db:
            db.executescript('create table c(a references t(id));insert into c values(999);')
        self.cli('inspect',p,'--sqlite','exact',error='SQLITE_FOREIGN_KEY')
        (self.work/'bad.sqlite-journal').touch()
        self.cli('inspect',p,'--sqlite','exact',error='SQLITE_JOURNAL')

    def test_scope_and_pool(self):
        p=self.work/'db.sqlite'
        create_db(p)
        self.configure(p,dict(type='sqlite-exact',sha256='0'*64))
        policy=self.cfg.parent/'release.json'
        grant=json.loads(policy.read_bytes())
        pool=self.work/'pool.sqlite'
        grant['project_managed']=[str(pool)]
        policy.write_text(json.dumps(grant))
        for mode in ('exact','online'):
            self.cli('archive',pool,'--reason','test','--sqlite',mode,error='PROJECT_MANAGED')
        self.cli('archive',p,'--sqlite','exact','--reason','test',error='RELEASE_SCOPE_DENIED')
        self.assertTrue(p.exists())

    def test_sidecar_appears_after_snapshot(self):
        p=self.work/'db.sqlite'
        create_db(p)
        aid=self.cli('archive',p,'--sqlite','exact','--reason','test')['archive_id']
        wal=self.work/'db.sqlite-wal'
        wal.write_bytes(b'new transaction')
        self.cli('evict',aid,'--sealed',error='SQLITE_WAL_PENDING')
        self.assertTrue(p.exists())
        self.assertEqual(wal.read_bytes(),b'new transaction')

    def test_full_synthetic_cohort(self):
        from unittest.mock import patch
        with patch.dict(os.environ,self.env):
            result = dict(download_bytes=0,upload_bytes=0,peak_staging_bytes=0)
            engine = Engine(result)
            for i in range(168):
                s=self.work/'shards'/f'{i:03d}'
                original=shard(s)
                a=SimpleNamespace(source=str(s),operation='archive',from_commit=True,
                                  select=None,sqlite=None,reason='fixture',resource=None,tag=[])
                engine.run(a)
                self.assertEqual(result['file_count'],3)
                engine.run(SimpleNamespace(operation='evict',source=result['archive_id'],
                          sealed=True,consumers_guarded=True,dry_run=False))
                self.assertEqual(result['state'],'EVICTED')
                self.assertEqual([p.name for p in s.iterdir()],['commit.json'])
                engine.run(SimpleNamespace(operation='restore',source=str(s.parent/(s.name+'.archive-ref')),to=None))
                self.assertEqual({p.name:p.read_bytes() for p in s.iterdir()},original)
            self.assertEqual(len(engine.index(None)),168)
            engine.run(SimpleNamespace(operation='shard-status',source=str(self.work/'shards'),count=168))
            self.assertEqual(result['state'],'LOCAL')
