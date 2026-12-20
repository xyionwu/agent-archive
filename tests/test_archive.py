import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


def tree(root):
    return {str(p.relative_to(root)): (p.stat().st_mode, p.stat().st_mtime_ns,
            hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
            for p in [root, *root.rglob('*')]}


class Archive(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.work = self.base / 'work'
        self.src = self.work / '中文 space'
        self.ref = self.src.with_name(self.src.name + '.archive-ref')
        (self.src / 'empty').mkdir(parents=True)
        (self.src / '.hidden').touch()
        (self.src / 'data').write_bytes(b'abc')
        self.remote = self.base / 'store'
        self.remote.mkdir()
        self.cfg = self.base / 'cfg/agent-archive/config.yaml'
        self.cfg.parent.mkdir(parents=True)
        self.route = dict(root=str(self.work), backend='local', allow_archive=True,
                          allow_evict=True, required_verified_copies=1,
                          verification='full_readback_sha256')
        self.config = dict(version=1, routes=[self.route],
                           backends=dict(local=dict(type='local', test_only=True,root=str(self.remote))))
        self.save()
        self.env = dict(os.environ, XDG_CONFIG_HOME=str(self.base/'cfg'),
                        XDG_DATA_HOME=str(self.base/'state'))

    def save(self):
        self.cfg.write_text(json.dumps(self.config))

    def cli(self, *args, error=None):
        r = subprocess.run([sys.executable, '-m', 'agent_archive', *args, '--json'],
                           env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, int(bool(error)), (r.stdout, r.stderr))
        result = json.loads(r.stdout)
        self.assertEqual(result.get('error_code'), error, result)
        return result

    def archive(self):
        result = self.cli('archive', self.src, '--reason', '测试', '--tag', 'h2')
        self.id = result['archive_id']
        self.folder = self.remote / 'v1/archives' / self.id
        return result

    def test_roundtrip(self):
        (self.src/'large').write_bytes(os.urandom(9*1024**2))
        for i in range(500):
            (self.src/str(i)).write_text(str(i))
        expected = tree(self.src)
        result = self.archive()
        self.assertEqual(result['file_count'], 503)
        self.assertLess(result['peak_staging_bytes'], 1024**2)
        self.src.rename(self.base/'original')
        self.env['XDG_DATA_HOME'] += '2'
        self.cli('restore', self.ref)
        self.assertEqual(tree(self.src), expected)
        self.ref.unlink()
        self.env['XDG_DATA_HOME'] += '3'
        self.cli('reindex', '--backend', 'local')
        self.assertEqual(self.cli('list', '--tag', 'h2')['items'][0]['archive_id'], self.id)
        self.cli('restore', self.id, '--to', self.work/'copy')
        self.assertEqual(tree(self.work/'copy'), expected)
        self.cli('evict', self.id, '--sealed', error='POLICY_DENIED')

 
    def evict(self, **kw):
        return self.cli('evict', self.id, '--sealed', **kw)

    def test_release(self):
        expected = tree(self.src)
        self.archive()
        self.cli('verify', self.id)
        self.cli('evict', self.id, error='SEAL_REQUIRED')
        self.cli('evict', self.id, '--dry-run')
        self.assertTrue(self.src.exists())
        self.assertEqual(self.evict()['state'], 'EVICTED')
        self.assertFalse(self.src.exists())
        self.cli('restore', self.ref)
        self.assertEqual(tree(self.src), expected)
        old = self.id
        self.archive()
        self.assertTrue(self.src.with_name(self.src.name+'.'+old+'.archive-ref').exists())
        self.cli('recover')

    def test_file(self):
        self.src = self.work/'file'
        self.src.write_bytes(b'hello')
        self.ref = self.work/'file.archive-ref'
        self.archive()
        self.evict()
        self.cli('restore', self.ref)
        self.assertEqual(self.src.read_bytes(), b'hello')

    def test_corruption(self):
        self.archive()
        for name in ['objects/00000002','manifest.json','inventory.jsonl','COMMITTED']:
            p = self.folder/name
            raw = p.read_bytes()
            p.write_bytes(b'bad')
            self.evict(error='VERIFY_FAILED')
            self.cli('restore',self.ref,'--to',self.work/'other',error='VERIFY_FAILED')
            self.assertFalse((self.work/'other').exists())
            p.unlink()
            self.evict(error='NOT_FOUND')
            p.write_bytes(raw)
        (self.src/'new').touch()
        self.evict(error='SOURCE_CHANGED')
        self.assertTrue((self.src/'new').exists())

    def test_policy(self):
        self.cli('inspect', self.base, error='POLICY_DENIED')
        self.cli('inspect', self.work,error='POLICY_DENIED')
        for name in ['.env','.git','active.sqlite','job.pid']:
            p = self.src/name
            p.touch()
            self.cli('inspect',self.src,error='POLICY_DENIED')
            p.unlink()
        link = self.src/'link'
        link.symlink_to(self.base)
        self.cli('inspect',self.src,error='UNSUPPORTED_ENTRY')
        link.unlink()
        link.hardlink_to(self.src/'data')
        self.cli('inspect',self.src,error='UNSUPPORTED_ENTRY')
        link.unlink()
        self.config['defaults'] = dict(max_staging_bytes=30)
        self.save()
        self.cli('archive',self.src,'--reason','test',error='QUOTA_EXCEEDED')
        self.assertFalse(self.ref.exists())
        self.config.pop('defaults')
        self.route['required_verified_copies'] = 2
        self.save()
        self.archive()
        self.evict(error='INSUFFICIENT_COPIES')
        self.cli('restore',self.ref,error='TARGET_EXISTS')
        self.cli('restore',self.ref,'--to',self.base/'oops',error='POLICY_DENIED')
        ref = json.loads(self.ref.read_text())
        ref['storage_id'] = 'other'
        self.ref.write_text(json.dumps(ref,sort_keys=True,separators=(',',':'),ensure_ascii=False)+'\n')
        self.cli('verify',self.ref,error='VERIFY_FAILED')

    def inject(self, code, *args, expected=86):
        r = subprocess.run([sys.executable,'-c',
            'import os\nfrom agent_archive import main,Engine\n'+code+'\nmain()',*args,'--json'],
            env=self.env,capture_output=True,text=True)
        self.assertEqual(r.returncode,expected,(r.stdout,r.stderr))
        return r.stdout

    def test_interruptions(self):
        for phase in ('PLANNED','UPLOADING','VERIFIED','COMMITTED','REFERENCED',
                      'QUARANTINING','QUARANTINED','CLEANING','EVICTED'):
            for when in ('before','after'):
                with self.subTest(phase=phase,when=when):
                    self.setUp()
                    releasing = phase in ('QUARANTINING','QUARANTINED','CLEANING','EVICTED')
                    if releasing:
                        self.archive()
                    args = ('evict',self.id,'--sealed') if releasing else (
                        'archive', self.src,'--reason','test')
                    self.inject(f"""
orig=Engine.transition
def stop(self,state,**kw):
    if state=='{phase}' and '{when}'=='before': os._exit(86)
    orig(self,state,**kw)
    if state=='{phase}' and '{when}'=='after': os._exit(86)
Engine.transition=stop
""",*args)
                    partial = (phase,when) in [('CLEANING','after'),('EVICTED','before')]
                    for _ in range(2):
                        self.cli('recover',error='RECOVERY_REQUIRED' if partial else None)
                    if self.src.exists():
                        self.assertEqual((self.src/'data').read_bytes(),b'abc')
                    else:
                        self.assertIn(phase,('CLEANING','EVICTED'))
                        self.cli('restore',self.ref,'--to',self.work/'new')
                        self.assertEqual((self.work/'new/data').read_bytes(),b'abc')
                    if phase in ('COMMITTED','REFERENCED'):
                        self.assertTrue(self.ref.exists())

    def test_collision(self):
        self.archive()
        self.inject("""
orig=Engine.transition
def stop(self,state,**kw):
    orig(self,state,**kw)
    if state=='QUARANTINED': os._exit(86)
Engine.transition=stop
""",'evict',self.id,'--sealed')
        self.src.mkdir()
        (self.src/'new').touch()
        self.cli('recover',error='RECOVERY_REQUIRED')
        self.assertTrue((self.src/'new').exists())
        self.assertTrue((self.work/('.archive-'+self.id)/'data').exists())

    def test_lock(self):
        import fcntl
        self.cli('list')
        with (self.base/'state/agent-archive/lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            self.cli('doctor')
            for p in (self.src,self.src/'data'):
                self.cli('archive',p,'--reason','test','--lock-timeout','0',error='BUSY')

    def test_failures(self):
        for code in ["""from agent_archive.fs import Local
def fail(*a): raise OSError(28,'secret-token')
Local.put=fail""","""def fail(*a): raise OSError(28,'secret-token')
Engine.publish_ref=fail"""]:
            self.setUp()
            result = self.inject(code,'archive',self.src,'--reason','test',expected=1)
            self.assertNotIn('secret-token',result)
            self.assertFalse(self.ref.exists())
            self.assertTrue(self.src.exists())
            self.cli('recover')
            self.assertEqual(self.ref.exists(),'publish_ref' in code)

    def test_malicious_inventory(self):
        from agent_archive.fs import encode, digest
        from agent_archive.snapshot import ref_for
        self.archive()
        inv = self.folder/'inventory.jsonl'
        items = [json.loads(line) for line in inv.read_bytes().splitlines()]
        manifest = self.folder/'manifest.json'
        m = json.loads(manifest.read_text())
        for name in ('../outside','/absolute','.hidden','.HIDDEN','./x','..'):
            items[2]['path'] = name
            inv.write_bytes(b''.join(map(encode,items)))
            m['inventory_sha256'] = digest(inv.read_bytes())
            manifest.write_bytes(encode(m))
            (self.folder/'COMMITTED').write_bytes(encode(dict(
                archive_id=self.id,version=1,manifest_sha256=digest(encode(m)))))
            self.ref.write_bytes(encode(ref_for(m)))
            destination = self.work/'other'
            self.cli('restore',self.ref,'--to',destination,
                     error='POLICY_DENIED' if name=='..' else 'VERIFY_FAILED')
            self.assertFalse(destination.exists())

    def test_partial_cleanup(self):
        self.archive()
        self.inject("""
from pathlib import Path
orig=Path.unlink
def stop(self,*args,**kw):
    orig(self,*args,**kw)
    if self.name=='data': os._exit(86)
Path.unlink=stop
""",'evict',self.id,'--sealed')
        q = self.work/('.archive-'+self.id)
        self.assertTrue((q/'.hidden').exists())
        self.assertFalse((q/'data').exists())
        for _ in range(2):
            self.cli('recover',error='RECOVERY_REQUIRED')
            self.assertFalse(self.src.exists())
        self.cli('restore',self.ref,'--to',self.work/'other')
        self.assertEqual((self.work/'other/data').read_bytes(),b'abc')

    def test_races(self):
        result = self.inject("""
from agent_archive.fs import Local
from pathlib import Path
import sys
orig=Local.put
def change(self,*a):
    orig(self,*a)
    (Path(sys.argv[2])/'new').touch()
Local.put=change
""",'archive',self.src,'--reason','test',expected=1)
        self.assertEqual(json.loads(result)['error_code'],'SOURCE_CHANGED')
        self.assertTrue((self.src/'new').exists())
        self.archive()
        result = self.inject("""
import agent_archive.core as core
orig=core.move
def race(src,dst):
    dst.write_text('independent')
    orig(src,dst)
core.move=race
""",'restore',self.ref,'--to',self.work/'copy',expected=1)
        self.assertEqual(json.loads(result)['error_code'],'TARGET_EXISTS')
        self.assertEqual((self.work/'copy').read_text(),'independent')

    def test_secrets_and_routes(self):
        self.env['OSS_ACCESS_KEY_SECRET']='synthetic-private-value'
        for reason in ('synthetic-private-value','https://example.org/a?Signature=secret'):
            result=self.cli('archive',self.src,'--reason',reason,error='SENSITIVE_METADATA')
            self.assertNotIn(reason,str(result))
        self.config['routes'].append(dict(self.route, root=str(self.src/'empty'),
                                          allow_archive=False))
        self.save()
        self.cli('inspect',self.src,error='POLICY_DENIED')
        self.config['routes'].append(self.route)
        self.save()
        self.cli('doctor',error='CONFIG_INVALID')

    def test_restore_interrupt(self):
        self.archive()
        dst = self.work/'fresh'
        self.inject("""
from agent_archive.snapshot import Snapshot
def stop(*a): os._exit(86)
Snapshot.object=stop
""",'restore',self.ref,'--to',dst)
        self.assertFalse(dst.exists())
        for _ in range(2):
            report = self.cli('recover',error='RECOVERY_REQUIRED')
            row = next(r for r in report['items'] if 'stage' in r)
            self.assertEqual(row['target'],str(dst))
            self.assertTrue(Path(row['stage']).exists())

    def test_extra_metadata(self):
        p = self.src/'data'
        if sys.platform=='darwin':
            subprocess.run(['xattr','-w','test.archive','value',p],check=True)
        else:
            os.setxattr(p,'user.test',b'value')
        self.cli('inspect',self.src,error='UNSUPPORTED_ENTRY')

    def test_rebind_and_nested(self):
        self.archive()
        other=self.base/'other'
        other.mkdir()
        import shutil
        shutil.copytree(self.remote,other,dirs_exist_ok=True)
        self.config['backends']['local']['root']=str(other)
        self.save()
        self.evict(error='VERIFY_FAILED')
        self.assertTrue(self.src.exists())
        self.config['backends']['local']['root']=str(self.remote)
        self.save()
        self.ref.unlink()
        self.cli('recover','--dry-run')
        self.assertFalse(self.ref.exists())
        self.cli('recover')
        self.cli('verify',self.ref)
