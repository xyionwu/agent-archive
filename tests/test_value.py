import json
import unittest
import test_project_history
import test_ownership


class Triage(unittest.TestCase):
    setUp = test_ownership.Ownership.setUp
    save = test_ownership.Ownership.save
    cli = test_ownership.Ownership.cli
    grant = test_ownership.Ownership.grant
    fixture = test_project_history.ProjectHistory.fixture
    configure = test_project_history.ProjectHistory.configure
    cleanup_args = test_ownership.Ownership.cleanup_args
    history = ['--history-evidence','fixture retired, no consumer or active writer']

    def facts(self, value):
        return self.history+['--value',value,'--value-evidence','fixture provenance checked locally']

    def negative(self):
        for name,fact in [('cache/download.zip','redownload'),('scratch/tmp.bin','temporary'),
                          ('build/intermediate.tar','cheap-rebuild'),('logs/debug.log','expired-log'),
                          ('scratch/plain.tmp','temporary'),('copies/same.zip','verified-duplicate')]:
            path=self.fixture(name)
            default=self.cli('inspect',path,'--intent','cleanup',*self.history)
            self.assertEqual(default['classification'],'REVIEW')
            self.assertFalse(default['cleanup_eligible'])
            opts=self.facts(fact)
            r=self.cli('inspect',path,'--intent','cleanup',*opts)
            self.assertEqual(r['classification'],'DISPOSABLE')
            self.assertFalse(r['direct_delete_authorized'])
            self.assertFalse(r['cleanup_eligible'])
            self.assertEqual(r['recommendation'],'project_native_cleanup')
            archive=self.cli('archive',path,'--reason','fixture',*opts,error='USE_PROJECT_CLEANUP')
            self.assertEqual(archive['upload_bytes'],0)
            self.assertTrue(path.exists())
            self.assertFalse(path.with_name(path.name+'.archive-ref').exists())
        p=self.fixture('misc/unexplained.bin')
        self.cli(*self.cleanup_args(p),*self.history,error='VALUE_REVIEW_REQUIRED')
        self.cli(*self.cleanup_args(p),*self.facts('cheap-rebuild'),error='USE_PROJECT_CLEANUP')
        p=self.fixture('current/data.zip')
        result=self.cli(*self.cleanup_args(p),*self.facts('unique'),error='PROTECTED_ARTIFACT')
        self.assertEqual(result['classification'],'PROTECTED')
        self.assertEqual(result['upload_bytes'],0)
        self.assertFalse(list((self.base/'state/agent-archive/transactions').glob('*.json')))

    def positive(self):
        p=self.fixture('cache/gpu-checkpoint.bin')
        opts=self.history+['--value','expensive','--value-evidence','rebuild takes 31 GPU hours']
        r=self.cli('inspect',p,*opts)
        self.assertEqual(r['classification'],'ARCHIVABLE')
        self.assertTrue(r['cleanup_eligible'])
        done=self.cli(*self.cleanup_args(p),*opts)
        self.assertEqual(done['state'],'EVICTED')
        self.assertFalse(p.exists())
        self.cli('restore',done['ref_path'])
        self.assertEqual(p.read_bytes(),b'historical fixture')
        return done['archive_id']

    def test_no_upload(self):
        self.configure()
        self.negative()
        self.assertFalse(list(self.remote.iterdir()))

    def test_cost(self):
        self.configure()
        aid=self.positive()
        manifest=(self.remote/'v1/archives'/aid/'manifest.json').read_text()
        self.assertNotIn('GPU hours',manifest)
        tx=json.loads((self.base/'state/agent-archive/transactions'/(aid+'.json')).read_text())
        self.assertEqual(tx['value'],['expensive'])

    def test_uncertain(self):
        self.configure()
        p=self.fixture('logs/debug.log')
        for opts in [['--value','temporary'],self.facts('unknown'),
                     self.facts('expired-log')+['--value','audit']]:
            self.assertEqual(self.cli('inspect',p,*opts)['classification'],'REVIEW')
            self.cli('archive',p,'--reason','fixture',*opts,error='VALUE_REVIEW_REQUIRED')
        self.cli(*self.cleanup_args(p),*self.facts('requested-backup'),error='VALUE_REVIEW_REQUIRED')
        self.cli('archive',p,'--reason','fixture','--value','reuse','--value-evidence','password=abc',
                 error='SENSITIVE_METADATA')
        self.assertFalse(list(self.remote.iterdir()))
        self.cli('archive',p,'--reason','fixture',*self.facts('audit'))
        self.assertTrue(p.exists())
        self.assertEqual(self.cli('inspect',p,*self.facts('expired-log'))['classification'],'REVIEW')

    def test_protections(self):
        self.configure()
        p=self.fixture('scratch/out.bin')
        with p.open():
            self.assertEqual(self.cli('inspect',p,*self.facts('temporary'))['classification'],'PROTECTED')
        self.assertEqual(self.cli('inspect',p,*self.facts('active'))['classification'],'PROTECTED')
        self.assertEqual(self.cli('inspect',p.parent,'--select',p.name,
                                  *self.facts('temporary'))['classification'],'REVIEW')
        self.env.pop('CODEX_THREAD_ID')
        self.assertEqual(self.cli('inspect',p,*self.facts('temporary'))['classification'],'PROTECTED')

    def test_mixed_tree(self):
        self.configure()
        self.fixture('cache/out.bin')
        (self.src/'cache').mkdir()
        (self.src/'cache'/'x.bin').touch()
        self.cli('archive',self.src,'--reason','fixture',error='VALUE_REVIEW_REQUIRED')
        self.assertFalse(list(self.remote.iterdir()))
