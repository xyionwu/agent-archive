"""Subprocess barriers make overlap deterministic even for tiny payloads."""
from concurrent.futures import ThreadPoolExecutor
import json
import select
import subprocess
import sys
import time
import unittest

import test_archive
import test_resources


PAUSE = """
import sys
from agent_archive import Engine, main
from agent_archive.snapshot import Snapshot
def pause(cls, name):
    original = getattr(cls, name)
    def wrapper(*a, **kw):
        if name == 'put':
            result = original(*a, **kw)
        setattr(cls, name, original)
        print('READY', flush=True)
        assert sys.stdin.readline()
        return result if name == 'put' else original(*a, **kw)
    setattr(cls, name, wrapper)
pause(Snapshot, 'put') if sys.argv[1] == 'archive' else pause(Engine, 'dispatch')
main()
"""


class Concurrent(unittest.TestCase):
    setUp = test_archive.Archive.setUp
    save = test_archive.Archive.save
    cli = test_archive.Archive.cli
    configure = test_resources.Versions.configure

    def hold(self, *args):
        p = subprocess.Popen([sys.executable, '-c', PAUSE, *args, '--json'],
                             text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=self.env)
        def cleanup():
            if p.poll() is None:
                p.kill()
            p.communicate()
        self.addCleanup(cleanup)
        self.assertTrue(select.select([p.stdout], [], [], 60)[0])
        self.assertEqual(p.stdout.readline().strip(), 'READY')
        return p

    def resume(self, p):
        output = p.communicate('go\n', timeout=90)[0]
        self.assertEqual(p.returncode, 0, output)
        return json.loads(output)

    def blocked(self, p, scope, *args):
        result = self.cli(*args, '--lock-timeout', '0.15', error='BUSY')
        self.assertEqual(result['lock_conflict']['pid'], p.pid)
        self.assertEqual(result['lock_conflict']['scope'], scope)
        self.assertGreater(result['lock_attempts'], 1)

    def test_overlap(self):
        first = self.hold('archive', self.src, '--reason', 'first')
        self.cli('doctor')
        self.cli('inspect', self.src)
        self.cli('list')
        for target in (self.src, self.src/'data', self.work):
            self.blocked(first, 'path', 'archive', target, '--reason', 'busy')
        self.blocked(first, 'maintenance', 'recover', '--dry-run')
        self.blocked(first, 'maintenance', 'reindex', '--backend', 'local')
        other = self.work/'other'
        other.write_bytes(b'parallel')
        second = self.cli('archive', other, '--reason', 'second')
        aid = second['archive_id']
        self.cli('status', aid)
        self.cli('verify', aid)
        self.cli('restore', aid, '--to', self.work/'copy')
        self.assertEqual((self.work/'copy').read_bytes(), other.read_bytes())
        self.assertEqual(len(self.cli('list')['items']), 1)
        one = self.resume(first)
        self.assertEqual(len(self.cli('list')['items']), 2)
        self.cli('verify', one['archive_id'])
        self.ids = [one['archive_id'], aid]

    def test_project_mutex(self):
        import json
        lock = self.work/'producer.lock'
        lock.touch()
        self.config['release_scope'] = 'release.json'
        self.save()
        scope = self.cfg.parent/'release.json'
        entries = {str(p):dict(type='file',locks=[str(lock)]) for p in (self.src,self.work/'x')}
        scope.write_text(json.dumps(dict(version=1,entries=entries)))
        scope.chmod(0o600)
        p = self.hold('inspect',self.src)
        self.blocked(p,'producer','inspect',self.work/'x')
        self.resume(p)

    def test_wait_and_crash(self):
        p = self.hold('recover', '--dry-run')
        self.cli('doctor')
        self.blocked(p, 'maintenance', 'list')
        with ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(self.cli, 'inspect', self.src, '--lock-timeout', '5')
            time.sleep(0.5)
            self.resume(p)
            self.assertGreater(waiting.result()['lock_attempts'], 1)
        p = self.hold('archive', self.src, '--reason', 'interrupt')
        p.kill()
        p.wait()
        self.cli('archive', self.src, '--reason', 'retry')
        self.assertFalse(list((self.base/'state/agent-archive/locks').glob('*.active')))
        for invalid in ('nan','inf','-1','3601'):
            self.cli('list','--lock-timeout',invalid,error='INVALID_ARGUMENT')

    def test_release_and_restore(self):
        aid = self.cli('archive', self.src, '--reason', 'test')['archive_id']
        p = self.hold('evict', aid, '--sealed')
        self.blocked(p,'path','inspect',self.src)
        self.blocked(p,'path','restore',self.ref)
        self.blocked(p,'path','evict',aid,'--sealed')
        self.cli('restore',aid,'--to',self.work/'copy')
        self.assertEqual(self.resume(p)['state'],'EVICTED')
        p = self.hold('restore',self.ref)
        self.blocked(p,'path','restore',aid,'--to',self.src)
        self.blocked(p,'path','archive',self.src,'--reason','test')
        self.assertEqual(self.resume(p)['state'],'RESTORED')

    def test_managed(self):
        self.configure()
        p = self.hold('archive', self.src, '--reason','version','--resource',self.rid)
        self.cli('history',self.rid)
        self.blocked(p,'resource','prune',self.rid,'--dry-run')
        aid = self.resume(p)['archive_id']
        p = self.hold('pin',aid)
        self.blocked(p,'resource','restore',aid,'--to',self.work/'copy')
        self.resume(p)

    def test_concurrent_index(self):
        def archive(i):
            f = self.work/str(i)
            f.write_text(str(i))
            return self.cli('archive', f, '--reason','test')['archive_id']
        with ThreadPoolExecutor(8) as pool:
            ids = set(pool.map(archive,range(16)))
        self.assertEqual(len(ids),16)
        self.assertEqual({r['archive_id'] for r in self.cli('list')['items']},ids)
