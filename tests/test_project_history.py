import json
import subprocess
import unittest

import test_ownership
from test_production import create_db, sha


class ProjectHistory(unittest.TestCase):
    setUp = test_ownership.Ownership.setUp
    save = test_ownership.Ownership.save
    cli = test_ownership.Ownership.cli
    grant = test_ownership.Ownership.grant
    cleanup_args = test_ownership.Ownership.cleanup_args
    evidence = ['--history-evidence','Synthetic job retired, producer stopped, consumers migrated',
                '--value','unique','--value-evidence','Only preserved result of the fixture']

    def configure(self,spec=None,sid=None):
        test_ownership.Ownership.setup_project(self,spec,sid)
        self.policy.update(project_history=True,rules=[])
        self.grant()

    def fixture(self,name):
        f=self.project/name
        f.parent.mkdir(parents=True,exist_ok=True)
        f.write_bytes(b'historical fixture')
        return f

    def exercise(self):
        self.assertEqual(self.cli('doctor')['history_projects'],[str(self.project)])
        a=self.fixture('jobs/finance-MED-39/output/old-v32.zip')
        b=self.fixture('.docker-recovery/20270101/3.tar')
        db=self.project/'different/run42/archive.sqlite'
        db.parent.mkdir(parents=True)
        create_db(db)
        checksum=sha(db)
        self.cli(*self.cleanup_args(a),error='HISTORY_EVIDENCE_REQUIRED')
        self.assertIn('HISTORY_EVIDENCE_REQUIRED',self.cli('inspect',a)['blockers'])
        self.assertTrue(self.cli('inspect',a,*self.evidence)['cleanup_eligible'])
        self.cli(*self.cleanup_args(self.fixture('jobs/finance-MED-39/current/a.zip')),
                 *self.evidence,error='PROTECTED_ARTIFACT')
        aid=self.cli('archive',a,'--reason','backup',*self.evidence)['archive_id']
        self.assertTrue(a.exists())
        evict=['evict',aid,'--intent','cleanup','--sealed']
        self.cli(*evict,error='HISTORY_EVIDENCE_REQUIRED')
        owner=self.env.pop('CODEX_THREAD_ID')
        self.cli(*evict,*self.evidence[:2],error='OWNER_MISMATCH')
        self.env['CODEX_THREAD_ID']=owner
        done=self.cli(*evict,*self.evidence[:2])
        self.assertEqual(done['upload_bytes'],0)
        self.assertFalse(a.exists())
        tx=json.loads((self.base/'state/agent-archive/transactions'/(aid+'.json')).read_text())
        self.assertEqual(tx['history_evidence'],self.evidence[1])
        ids=[aid]
        for p,opts in [(b,[]),(db,['--sqlite','exact'])]:
            result=self.cli(*self.cleanup_args(p),*opts,*self.evidence)
            self.assertTrue(result['restore_verified'])
            self.assertEqual(result['state'],'EVICTED')
            self.assertFalse(p.exists())
            ids.append(result['archive_id'])
        for p in (a,b,db):
            self.cli('restore',str(p)+'.archive-ref')
        self.assertEqual(sha(db),checksum)
        self.assertEqual(a.read_bytes(),b'historical fixture')
        self.assertEqual(b.read_bytes(),a.read_bytes())
        return ids

    def test_new_resources(self):
        self.configure()
        self.exercise()

    def test_protection(self):
        self.configure()
        for n in ['src/model.bin','config/config.bin','v4/secret.tar','old/private.key.gz',
                  'old/restore.py','scripts/x.zip','history/config.json.gz','draft/active.bin',
                  'jobs/new/candidates/run.zip','.claude/cache.bin','current.zip','v1/index.json']:
            self.cli(*self.cleanup_args(self.fixture(n)),*self.evidence,error='PROTECTED_ARTIFACT')
        outside=self.work/'ant_poc_exp2'
        outside.mkdir()
        f=outside/'old.zip'
        f.touch()
        self.cli(*self.cleanup_args(f),*self.evidence,error='EVICTION_DISABLED')
        self.fixture('other/.running')
        self.cli(*self.cleanup_args(self.fixture('other/ab/old.zip')),*self.evidence,error='ACTIVE_ARTIFACT')
        self.fixture('managed/.agent-archive.yaml').write_text('mode: managed\n')
        self.cli(*self.cleanup_args(self.fixture('managed/x.tar')),*self.evidence,error='PROJECT_MANAGED')
        self.assertFalse(list(self.remote.iterdir()))

    def test_git_and_selection(self):
        self.configure()
        f=self.fixture('repo/history/demo.zip')
        subprocess.run(['git','init','-q',str(f.parent)],check=True)
        subprocess.run(['git','-C',str(f.parent),'add','demo.zip'],check=True)
        self.cli(*self.cleanup_args(f),*self.evidence,error='TRACKED_OR_UNKNOWN')
        target=self.fixture('repo/history/new.zip')
        args=self.cleanup_args(f.parent)+self.evidence+['--select',target.name]
        self.cli(*args,'--select',f.name,error='TRACKED_OR_UNKNOWN')
        self.cli(*args)
        self.assertFalse(target.exists())
        self.assertTrue(f.exists())

    def test_no_fallback(self):
        self.configure()
        self.policy['rules']=[dict(type='selection',path='jobs/finance-MED-35/archive/r7-v*-qc',
                                   members=['qc-internal.zip'])]
        self.grant()
        (self.zip/'whole.zip').touch()
        self.cli(*self.cleanup_args(self.zip),'--select','whole.zip',*self.evidence,
                 error='RELEASE_SCOPE_DENIED')
        self.scope['policies'].append(dict(self.policy,name='other',owner_sha256='0'*64))
        self.grant()
        self.cli(*self.cleanup_args(self.part),*self.evidence,error='AMBIGUOUS_OWNER')

    def test_changed_since_backup(self):
        self.configure()
        aid=self.cli('archive',self.part,'--reason','backup',*self.evidence)['archive_id']
        self.part.write_bytes(b'changed')
        self.cli('evict',aid,'--intent','cleanup','--sealed',*self.evidence[:2],error='SOURCE_CHANGED')
        self.assertEqual(self.part.read_bytes(),b'changed')
