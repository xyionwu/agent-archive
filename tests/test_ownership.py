import hashlib
import json
import secrets
import unittest

import test_archive
from test_production import create_db, sha
from agent_archive.fs import Local, encode


class Ownership(unittest.TestCase):
    setUp = test_archive.Archive.setUp
    save = test_archive.Archive.save
    cli = test_archive.Archive.cli
    inject = test_archive.Archive.inject

    def setup_project(self, spec=None, sid=None):
        self.project = self.work/'ant_poc_exp'
        self.parts = self.project/'.docker-recovery/oss-1217-parts'
        self.parts.mkdir(parents=True)
        self.zip = self.project/'jobs/finance-MED-35/archive/r7-v4-qc'
        self.zip.mkdir(parents=True)
        self.part = self.parts/'2.tar.aa'
        self.part.write_bytes(b'docker fixture')
        self.env.pop('AGENT_ARCHIVE_RELEASE_TOKEN',None)
        self.thread = '01234567-1234-1234-1234-0123456789ab'
        self.env['CODEX_THREAD_ID'] = self.thread
        self.policy = dict(name='ant-history',project=str(self.project),
            owner_sha256=hashlib.sha256(('codex:'+self.thread).encode()).hexdigest(),
            rules=[dict(type='file',path='.docker-recovery/oss-1217-parts/*'),
                   dict(type='selection',path='jobs/finance-MED-35/archive/r7-v*-qc',
                        members=['qc-internal.zip','manifest.json','SHA256SUMS']),
                   dict(type='file',path='jobs/finance-MED-35/oss-versions-1217/part*'),
                   dict(type='sqlite-exact',path='history/*.sqlite')])
        self.scope = dict(version=1,storage_id=sid or Local(self.config['backends']['local']).sid,
                          entries={},policies=[self.policy])
        if spec:
            self.config['backends']={'local':spec}
        self.config['release_scope']='release.json'
        self.save()
        self.grant()

    def grant(self):
        f=self.cfg.parent/'release.json'
        f.write_text(json.dumps(self.scope))
        f.chmod(0o600)

    def cleanup_args(self, p):
        return ['archive',p,'--reason','synthetic history','--intent','cleanup','--sealed']

    def roundtrip(self):
        result=self.cli('archive',self.part,'--reason','backup')
        self.assertEqual(result['intent'],'backup')
        self.assertEqual(result['state'],'REFERENCED')
        self.assertTrue(self.part.exists())
        aid=result['archive_id']
        self.cli('evict',aid,'--sealed',error='CLEANUP_INTENT_REQUIRED')
        self.cli(*self.cleanup_args(self.part),error='EXISTING_REF')
        self.env.pop('CODEX_THREAD_ID')
        self.cli('evict',aid,'--intent','cleanup','--sealed',error='OWNER_MISMATCH')
        self.env['CODEX_THREAD_ID']=self.thread
        # Model a 0.4.1 transaction that has neither owner nor intent.
        tx=self.base/'state/agent-archive/transactions'/(aid+'.json')
        old=json.loads(tx.read_bytes())
        old.pop('owner')
        old.pop('intent')
        tx.write_bytes(encode(old))
        self.cli('evict',aid,'--intent','cleanup','--dry-run')
        self.assertTrue(self.part.exists())
        done=self.cli('evict',aid,'--intent','cleanup','--sealed')
        self.assertTrue(done['restore_verified'])
        self.assertEqual(done['upload_bytes'],0)
        self.assertFalse(self.part.exists())
        self.cli('restore',str(self.part)+'.archive-ref')
        self.assertEqual(self.part.read_bytes(),b'docker fixture')
        qc=['qc-internal.zip','manifest.json','SHA256SUMS']
        for name in qc+['r7-v4.zip']:
            (self.zip/name).write_text(name)
        args=self.cleanup_args(self.zip)
        for n in qc:
            args.extend(['--select',n])
        self.cli(*args,'--select','r7-v4.zip',error='RELEASE_SCOPE_DENIED')
        done=self.cli(*args)
        self.assertEqual(done['state'],'EVICTED')
        self.assertEqual([f.name for f in self.zip.iterdir()],['r7-v4.zip'])
        self.cli('restore',str(self.zip)+'.archive-ref')
        for n in qc+['r7-v4.zip']:
            self.assertEqual((self.zip/n).read_text(),n)
        return aid, done['archive_id']

    def test_ant(self):
        self.setup_project()
        self.roundtrip()

    def test_finance(self):
        self.setup_project()
        f=self.project/'jobs/finance-MED-35/oss-versions-1217/part0001'
        f.parent.mkdir(parents=True)
        f.write_bytes(b'finance')
        self.assertEqual(self.cli('doctor')['release_policies'],['ant-history'])
        self.assertTrue(self.cli('inspect',f,'--intent','cleanup')['cleanup_eligible'])
        marker=self.project/'.agent-archive.yaml'
        marker.write_text('mode: managed\n')
        self.cli(*self.cleanup_args(f),error='PROJECT_MANAGED')
        marker.unlink()
        self.policy['rules'].append(dict(self.policy['rules'][-2]))
        self.grant()
        self.cli(*self.cleanup_args(f),error='AMBIGUOUS_OWNER')
        self.policy['rules'].pop()
        self.grant()
        done=self.cli(*self.cleanup_args(f))
        self.assertEqual(done['state'],'EVICTED')
        self.assertTrue(done['restore_verified'])
        self.cli('restore',str(f)+'.archive-ref')
        self.assertEqual(f.read_bytes(),b'finance')

    def test_policy_revocation(self):
        self.setup_project()
        self.inject("""from agent_archive.snapshot import Snapshot
from pathlib import Path
fn=Snapshot.verify
def revoke(self,m,target=None):
    fn(self,m,target)
    if target:
        p=Path(os.environ['XDG_CONFIG_HOME'])/'agent-archive/release.json'
        p.write_text('{"entries":{},"version":1}')
Snapshot.verify=revoke""",*self.cleanup_args(self.part),expected=1)
        self.assertTrue(self.part.exists())
        self.assertTrue(self.part.with_name('2.tar.aa.archive-ref').exists())

    def test_boundaries(self):
        self.setup_project()
        self.cli(*self.cleanup_args(self.part)[:-1],error='SEAL_REQUIRED')
        self.cli('archive',self.part,'--sealed','--reason','backup',error='CLEANUP_INTENT_REQUIRED')
        for name in ('restore.py','index.json','credentials.zip','current.tar','env.yaml','README.md'):
            f=self.parts/name
            f.touch()
            self.cli(*self.cleanup_args(f),error='PROTECTED_ARTIFACT')
        for child in ('jobs/finance-MED-38/oss-versions-1217/part0001','jobs/finance-MED-35/candidates/x.zip'):
            f=self.project/child
            f.parent.mkdir(parents=True)
            f.touch()
            self.cli(*self.cleanup_args(f),error='EVICTION_DISABLED')
        self.env['CODEX_THREAD_ID']='11234567-1234-1234-1234-0123456789ab'
        self.cli(*self.cleanup_args(self.part),error='OWNER_MISMATCH')
        self.env['CODEX_THREAD_ID']=self.thread
        self.scope['entries'][str(self.part)]={'type':'file','sha256':'0'*64}
        self.grant()
        self.cli(*self.cleanup_args(self.part),error='RELEASE_SCOPE_DENIED')
        self.scope['entries'].clear()
        self.scope['storage_id']='0'*64
        self.grant()
        self.cli(*self.cleanup_args(self.part),error='STORAGE_MISMATCH')
        self.assertFalse(list(self.remote.iterdir()))

    def test_changed_and_corrupt(self):
        self.setup_project()
        aid=self.cli('archive',self.part,'--reason','backup')['archive_id']
        args=['evict',aid,'--sealed','--intent','cleanup']
        self.part.write_bytes(b'new')
        self.cli(*args,error='SOURCE_CHANGED')
        self.assertEqual(self.part.read_bytes(),b'new')
        (self.remote/'v1/archives'/aid/'objects/00000001').write_bytes(b'bad')
        self.cli(*args,error='VERIFY_FAILED')
        self.assertTrue(self.part.exists())

    def test_token_sqlite(self):
        self.setup_project()
        token=secrets.token_hex(24)
        self.env['AGENT_ARCHIVE_RELEASE_TOKEN']=token
        self.policy['owner_sha256']=hashlib.sha256(('token:'+token).encode()).hexdigest()
        self.grant()
        db=self.project/'history/sealed.sqlite'
        db.parent.mkdir()
        create_db(db)
        before=sha(db)
        self.cli(*self.cleanup_args(db),'--sqlite','online',error='ONLINE_BACKUP_ONLY')
        self.cli(*self.cleanup_args(db),'--sqlite','exact')
        self.assertFalse(db.exists())
        self.cli('restore',str(db)+'.archive-ref')
        self.assertEqual(sha(db),before)
