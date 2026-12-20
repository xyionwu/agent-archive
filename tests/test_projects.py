import json
import unittest
from pathlib import Path

import test_archive


class ProjectTests(unittest.TestCase):
    save = test_archive.Archive.save
    cli = test_archive.Archive.cli

    def setUp(self):
        test_archive.Archive.setUp(self)
        self.marker = self.work/'.agent-archive.yaml'
        self.out = self.src/'data'

    def experiment(self):
        self.root = self.work/'sample'
        cfg = self.root/'configs'
        for kind in ('datasets','checkpoints','tests'):
            (cfg/kind).mkdir(parents=True)
        self.paths = cfg/'paths.json'
        self.paths.write_text(json.dumps(dict(schema_version=1, dataset_root_dir=str(self.work/'datasets'),
                checkpoint_root_dir=str(self.base/'checkpoints'), test_root_dir=str(self.base/'external'))))
        self.entry = cfg/'tests/demo/resource.json'
        self.entry.parent.mkdir()
        self.entry.write_text(json.dumps(dict(schema_version=1,id='tests/demo',
            aliases=['previous'],links=dict(files=['outputs/linked']))))
        self.config['projects'] = [dict(root=str(self.root), registry='experiment-helper')]
        self.save()

    def test_rules_apply_to_tree_and_ancestors(self):
        self.marker.write_text("mode: fallback\nmanaged_by: example\nexclude: ['中文 space/data/**']\n")
        child = self.src/'.agent-archive.yaml'
        child.write_text("mode: fallback\nexclude: []\n")
        self.cli('archive',self.out,'--reason','test',error='PROJECT_MANAGED')
        self.cli('inspect',self.src,error='PROJECT_MANAGED')
        self.assertEqual(self.cli('inspect',self.src/'.hidden')['project_policy']['decision'],'fallback')
        self.assertFalse(list(self.remote.iterdir()))
        self.marker.write_text('mode: managed\n')
        self.cli('inspect',self.src/'.hidden',error='PROJECT_MANAGED')

    def test_bad_project_cannot_grant(self):
        for text in ['mode: fallback\nbackend: other','mode: fallback\nallow_archive: true',
                     'mode: fallback\nexclude: [../elsewhere]', 'mode: fallback\nmode: managed',
                     'mode: fallback\nexclude: [', 'mode: fallback\nexclude: &x [a]']:
            self.marker.write_text(text)
            self.cli('archive',self.out,'--reason','test',error='PROJECT_POLICY_INVALID')
        self.marker.unlink()
        self.marker.symlink_to(self.cfg)
        self.cli('inspect',self.src,error='PROJECT_POLICY_INVALID')
        self.assertFalse(list(self.remote.iterdir()))

    def test_fallback_roundtrip_and_new_project_rule(self):
        self.experiment()
        old = self.root/'outputs/tests/historical'
        old.mkdir(parents=True)
        (old/'report').write_bytes(b'synthetic')
        r = self.cli('archive',old,'--reason','not registered')
        self.assertEqual(r['project_policy']['decision'],'fallback')
        self.cli('restore',r['archive_id'],'--to',old.parent/'demo',error='PROJECT_MANAGED')
        self.cli('restore',r['archive_id'],'--to',old.parent/'copy')
        self.assertEqual((old.parent/'copy/report').read_bytes(),b'synthetic')
        entry = self.entry.parent.parent/'historical/resource.json'
        entry.parent.mkdir()
        entry.write_text(json.dumps(dict(schema_version=1,id='tests/historical')))
        self.cli('evict',r['archive_id'],'--sealed',error='PROJECT_MANAGED')
        self.cli('archive',old,'--reason','test',error='PROJECT_MANAGED')
        self.assertTrue(old.exists())

    def test_registry_scope(self):
        self.experiment()
        for p in [self.base/'external/demo/data',self.work/'datasets/unregistered',
                  self.root/'outputs/tests/demo',self.root/'outputs/tests/previous',
                  self.root/'outputs/linked',self.root/'outputs',self.root/'configs']:
            self.cli('inspect',p,error='PROJECT_MANAGED')
        self.cli('inspect',self.base/'other',error='POLICY_DENIED')
        self.entry.write_text('{}')
        self.cli('inspect',self.root/'outputs/other',error='PROJECT_POLICY_INVALID')
        self.cli('inspect',self.src)
        self.paths.unlink()
        self.cli('inspect',self.root/'outputs/other',error='PROJECT_POLICY_INVALID')
        self.cli('inspect',self.src)

    def test_resource_and_recovery_recheck(self):
        import hashlib
        from agent_archive.fs import Local
        self.env['AGENT_ARCHIVE_MANAGER_TOKEN']='m'*40
        self.config['resources']={'res_one':dict(source=str(self.src),
            storage_id=Local(self.config['backends']['local']).sid,
            manager_sha256=hashlib.sha256(b'm'*40).hexdigest(),allow_agent_prune=True)}
        self.save()
        self.cli('archive',self.src,'--resource','res_one','--reason','first')
        self.ref.unlink()
        self.marker.write_text('mode: managed\n')
        self.cli('prune','res_one',error='PROJECT_MANAGED')
        self.cli('recover',error='RECOVERY_REQUIRED')
        self.assertFalse(self.ref.exists())

    def test_file_profile_is_private_and_independent(self):
        try:
            import oss2
        except ImportError:
            self.skipTest('OSS SDK optional')
        self.config['backends']['local']=dict(type='oss',bucket='example-test',
                        prefix='test/',credential_source='user_file',credential_profile='ARCHIVE_OSS')
        self.save()
        self.env.update(ARCHIVE_OSS_ACCESS_KEY_ID='fake', ARCHIVE_OSS_ACCESS_KEY_SECRET='fake',
                        ARCHIVE_OSS_ENDPOINT='oss-cn-beijing.aliyuncs.com')
        self.cli('doctor',error='CREDENTIALS_MISSING')
        from agent_archive.credentials import profile
        source = self.base/'.env'
        source.write_text("OSS_ACCESS_KEY_ID=example-key\nOSS_ACCESS_KEY_SECRET='synthetic-secret'\n"
                          "IGNORED=other\nOSS_ENDPOINT=oss-cn-hangzhou.aliyuncs.com\n")
        source.chmod(0o600)
        keys = profile(source, importing=True)
        dest = self.cfg.parent/'credentials.env'
        dest.write_text(''.join(f'ARCHIVE_OSS_{key}={v}\n' for key,v in
                              zip(('ACCESS_KEY_ID','ACCESS_KEY_SECRET','ENDPOINT'),keys)))
        dest.chmod(0o600)
        first = self.cli('doctor')
        source.write_text('invalid')
        self.assertEqual(first['storage_ids'], self.cli('doctor')['storage_ids'])
        source.unlink()
        self.assertEqual(first['storage_ids'], self.cli('doctor')['storage_ids'])
        self.assertNotIn('synthetic-secret',str(first))
        self.cli('archive',self.out,'--reason','synthetic-secret',error='SENSITIVE_METADATA')
        dest.chmod(0o644)
        self.cli('doctor',error='CREDENTIALS_UNSAFE')
        dest.unlink()
        dest.symlink_to(self.cfg)
        self.cli('doctor',error='CREDENTIALS_UNSAFE')
