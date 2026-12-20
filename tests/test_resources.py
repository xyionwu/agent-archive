import secrets
import unittest

from agent_archive.fs import digest, Local, Failure
from agent_archive.resources import History
import test_archive


class Versions(unittest.TestCase):
    setUp = test_archive.Archive.setUp
    save = test_archive.Archive.save
    cli = test_archive.Archive.cli
    inject = test_archive.Archive.inject

    def configure(self, spec=None, sid=None):
        self.rid = 'res_data'
        self.store = Local(self.config['backends']['local'])
        if spec:
            self.config['backends'] = {'local': spec}
        token, admin = secrets.token_hex(32), secrets.token_hex(32)
        self.env.update(AGENT_ARCHIVE_MANAGER_TOKEN=token)
        self.admin = admin
        self.rule = dict(source=str(self.src), storage_id=sid or self.store.sid,
                         manager_sha256=digest(token.encode()), maintenance_sha256=digest(admin.encode()),
                         allow_agent_prune=True, keep_last=2, min_age_seconds=0, trash_seconds=1)
        self.config['resources'] = {self.rid:self.rule}
        self.save()

    def add(self, value):
        (self.src/'data').write_text(value)
        return self.cli('archive',self.src,'--reason','test','--resource',self.rid)['archive_id']

    def versions(self):
        self.configure()
        return [self.add(str(i)) for i in range(3)]

    def test_policy(self):
        a,b,c = self.versions()
        h = self.cli('history',self.rid)
        self.assertEqual(h['current'],c)
        self.assertEqual([r['supersedes'] for r in h['items']],['',a,b])
        self.rule.pop('min_age_seconds')
        self.save()
        self.assertEqual(self.cli('prune',self.rid)['count'],0)
        self.rule.update(min_age_seconds=0,active_refs=[a])
        self.save()
        self.assertEqual(self.cli('prune',self.rid)['items'][0]['blockers'],['ACTIVE_REFERENCE'])
        self.rule.update(active_refs=[])
        self.save()
        self.cli('pin',a)
        self.assertEqual(self.cli('prune',self.rid)['count'],0)
        self.cli('unpin',a)
        self.assertEqual(self.cli('prune',self.rid,'--dry-run')['count'],1)
        self.assertFalse(self.cli('trash',self.rid)['items'])
        self.assertEqual(self.cli('prune',self.rid)['count'],1)
        self.assertEqual(self.cli('prune',self.rid)['count'],0)
        self.assertEqual(self.cli('status',a)['lifecycle'],'TRASHED')
        self.cli('restore',a,'--to',self.work/'copy')
        self.assertEqual((self.work/'copy/data').read_text(),'0')
        self.env['XDG_DATA_HOME']+='new'
        self.cli('reindex','--backend','local')
        self.assertEqual({r['archive_id'] for r in self.cli('list')['items']},{b,c})
        self.cli('untrash',a)
        self.assertEqual(self.cli('history',self.rid)['current'],c)
        self.assertEqual(len(self.cli('list')['items']),3)
        self.add('next')

    def test_permissions(self):
        a,b,c = self.versions()
        self.cli('purge',self.rid,error='POLICY_DENIED')
        self.cli('archive',self.src,'--reason','oops',error='RESOURCE_REQUIRED')
        other = self.work/'other'
        other.mkdir()
        self.config['resources']['res_other']=dict(self.rule,source=str(other),
                                                   manager_sha256=digest(b'x'*32))
        self.save()
        self.cli('prune','res_other',error='POLICY_DENIED')
        self.cli('archive',other,'--reason','oops','--resource',self.rid,error='RESOURCE_MISMATCH')
        self.env['AGENT_ARCHIVE_MANAGER_TOKEN']='x'*32
        self.cli('pin',a,'--resource','res_other',error='RESOURCE_MISMATCH')
        self.cli('prune',self.rid,error='POLICY_DENIED')
        self.cli('unpin',a,error='POLICY_DENIED')
        self.assertTrue((self.remote/'v1/archives'/a/'COMMITTED').exists())

    def test_resumable_purge(self):
        a,b,c = self.versions()
        self.rule['trash_seconds']=30
        self.save()
        self.cli('prune',self.rid)
        self.env['AGENT_ARCHIVE_MAINTENANCE_TOKEN']=self.admin
        self.rule['trash_seconds']=1
        self.save()
        self.assertEqual(self.cli('purge',self.rid)['count'],0)
        future = 'import time\nnow=time.time()+100\ntime.time=lambda:now\n'
        self.inject(future+"""
from agent_archive.fs import Local
orig=Local.remove
def stop(self,key):
    orig(self,key)
    if 'objects/' in key: os._exit(86)
Local.remove=stop
""",'purge',self.rid)
        self.assertEqual(self.cli('trash',self.rid)['items'][0]['state'],'PURGING')
        self.cli('untrash',a,error='INVALID_STATE')
        self.inject(future+'now+=100','purge',self.rid,expected=0)
        self.assertEqual(self.cli('history',self.rid)['items'][0]['state'],'PURGED')
        self.cli('restore',a,'--to',self.work/'missing',error='SNAPSHOT_RETIRED')
        self.assertEqual({r['archive_id'] for r in self.cli('list')['items']},{b,c})
        self.assertEqual([p.name for p in (self.remote/'v1/archives'/a).rglob('*') if p.is_file()],
                         ['manifest.json'])
        self.cli('verify',c)
        self.cli('recover')

    def test_corruption(self):
        a,b,c = self.versions()
        (self.remote/'v1/archives'/c/'objects/00000002').write_bytes(b'broken')
        self.cli('prune',self.rid,error='VERIFY_FAILED')
        self.assertFalse(self.cli('trash',self.rid)['items'])
        sorted((self.remote/'v1/resources'/self.rid/'events').iterdir())[1].unlink()
        self.cli('prune',self.rid,error='HISTORY_CONFLICT')

    def test_history_race(self):
        a,b,c = self.versions()
        history = History(self.store,self.rid)
        self.cli('pin',a)
        with self.assertRaisesRegex(Failure,'HISTORY_CONFLICT'):
            history.append('TRASH',a,seconds=1)
        self.assertTrue(self.cli('history',self.rid)['items'][0]['pinned'])

    def test_recover_registration(self):
        self.configure()
        self.inject("""
from agent_archive.resources import History
def stop(*a,**kw): os._exit(86)
History.append=stop
""",'archive',self.src,'--resource',self.rid,'--reason','test')
        self.assertFalse(self.ref.exists())
        for _ in range(2):
            self.cli('recover')
        self.assertEqual(len(self.cli('history',self.rid)['items']),1)
        self.cli('verify',self.ref)

    def test_legacy(self):
        old = self.cli('archive',self.src,'--reason','legacy')['archive_id']
        self.configure()
        self.add('first')
        self.add('second')
        self.add('third')
        self.assertEqual(self.cli('prune',self.rid)['count'],1)
        self.assertEqual(self.cli('status',old)['lifecycle'],'UNMANAGED')
        self.cli('verify',old)

    def test_live_ref_and_rebinding(self):
        a,b,c = self.versions()
        self.ref.write_bytes(self.src.with_name(self.src.name+'.'+a+'.archive-ref').read_bytes())
        self.cli('prune',self.rid,error='REF_CONFLICT')
        self.rule['storage_id']='0'*64
        self.save()
        self.cli('prune',self.rid,error='STORAGE_MISMATCH')

    def test_recheck_protection_at_purge(self):
        a,b,c = self.versions()
        self.rule['keep_last']=1
        self.save()
        self.assertEqual(self.cli('prune',self.rid)['count'],2)
        self.rule.update(active_refs=[a],keep_last=2)
        self.save()
        self.env['AGENT_ARCHIVE_MAINTENANCE_TOKEN']=self.admin
        plan = self.cli('purge',self.rid,'--dry-run')
        self.assertIn('ACTIVE_REFERENCE',plan['items'][0]['blockers'])
        self.assertIn('KEEP_LAST',plan['items'][1]['blockers'])
        self.assertEqual(plan['count'],0)
        self.rule['keep_last']=0
        self.save()
        self.cli('purge',self.rid,error='CONFIG_INVALID')
        self.assertTrue((self.remote/'v1/archives'/c/'COMMITTED').exists())
