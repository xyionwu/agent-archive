import os
import re
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
from contextlib import ExitStack
import uuid

import yaml

from .fs import (Local, check, decode, encode, exists, move, path, safe_name, scan, sync, write)
from .snapshot import METHOD, Snapshot, read_ref, ref_for, valid_id
from .resources import History, Resource, policies
from .projects import Projects
from . import database, selection, scoped, locking, ownership, value


class ConfigLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep)
        check(len(result) == len(node.value), 'CONFIG_INVALID')
        return result


def xdg(name, default):
    value = os.environ.get('XDG_' + name + '_HOME') or default
    p = Path(value).expanduser()
    check(p.is_absolute(), 'CONFIG_INVALID')
    return p.resolve() / 'agent-archive'


def overlap(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


class Engine:
    def __init__(self, result):
        self.r = result
        self.config = config = xdg('CONFIG', '~/.config')
        self.data = xdg('DATA', '~/.local/share')
        config_file = config/'config.yaml'
        check(config_file.is_file() and not config_file.is_symlink(), 'CONFIG_MISSING')
        self.configuration = config_file.read_text()
        cfg = yaml.load(self.configuration, Loader=ConfigLoader)
        check(cfg['version'] == 1 and cfg['routes'], 'CONFIG_INVALID')
        self.backends = cfg['backends']
        self.limit = cfg.get('defaults', {}).get('max_staging_bytes', 2**31)
        check(type(self.limit) is int and self.limit > 0, 'CONFIG_INVALID')
        self.routes = {}
        protected = [config, self.data, Path(__file__).resolve().parent]
        for name,spec in self.backends.items():
            check(re.fullmatch('[A-Za-z0-9_-]+',name), 'CONFIG_INVALID')
            allowed = {'type','root','test_only'} if spec['type']=='local' else {
                'type','bucket','prefix','credential_profile','credential_source'}
            check(set(spec)<=allowed,'CONFIG_INVALID')
            check(spec['type'] in ('local','oss'), 'CONFIG_INVALID')
            if spec['type'] == 'local':
                protected.append(Local(spec).root)
        for route in cfg['routes']:
            check(Path(route['root']).expanduser().is_absolute(), 'CONFIG_INVALID')
            root = path(route['root'])
            check(root not in self.routes and root.is_dir() and root != Path('/')
                  and root != Path.home() and not any(overlap(root,p) for p in protected)
                  and route['backend'] in self.backends and route['verification'] == METHOD
                  and type(route['required_verified_copies']) is int
                  and route['required_verified_copies'] > 0
                  and all(type(route[k]) is bool for k in ('allow_archive','allow_evict')),
                  'CONFIG_INVALID')
            for part in root.parts[1:]:
                safe_name(part)
            self.routes[root] = route
        self.projects = Projects(cfg.get('projects', []), self.routes, ConfigLoader)
        self.scope = scoped.load(config) if cfg.get('release_scope') == 'release.json' else {}
        self.resources = policies(self, cfg.get('resources', {}))
        self.logs = {}
        self.tx = self.data/'transactions'

    def route(self, p, backend=None, sqlite=False):
        scoped.protected(self,p)
        self.projects.check(p, self.r)
        roots = [k for k in self.routes if p.is_relative_to(k)]
        check(roots and not any(k.is_relative_to(p) for k in self.routes), 'POLICY_DENIED')
        root = max(roots, key=lambda k: len(k.parts))
        rule = self.routes[root]
        check(rule['allow_archive'] and (backend is None or rule['backend'] == backend)
              and p.parent.is_dir() and not p.is_mount(), 'POLICY_DENIED')
        parts = p.relative_to(root).parts
        for i,part in enumerate(parts):
            safe_name(part,sqlite and i==len(parts)-1)
        self.r.update(backend=rule['backend'], policy={k:rule[k] for k in (
            'root','allow_archive','allow_evict','required_verified_copies','verification')})
        return root, rule

    def store(self, name):
        check(name in self.backends, 'POLICY_DENIED')
        spec = self.backends[name]
        if spec['type'] == 'local':
            return Local(spec)
        from .oss import OSS
        return OSS(spec, self.config)

    def snapshot(self, backend, aid):
        self.r.update(archive_id=aid, backend=backend)
        return Snapshot(self.store(backend), backend, aid, self.r, self.limit)

    def index(self, ref):
        from contextlib import closing
        with closing(sqlite3.connect(self.data/'registry.sqlite')) as db, db:
            if ref:
                db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS records (id TEXT PRIMARY KEY, ref TEXT)')
            if ref:
                existing = db.execute('SELECT ref FROM records WHERE id=?',
                                      (ref['archive_id'],)).fetchone()
                data = encode(ref).decode()
                check(not existing or existing[0] == data, 'INDEX_CONFLICT')
                db.execute('INSERT OR IGNORE INTO records VALUES (?,?)', (ref['archive_id'],data))
            else:
                return [json.loads(row[0]) for row in db.execute('SELECT ref FROM records')]

    def transition(self, state, **fields):
        self.j.update(fields, state=state)
        write(self.tx/(self.j['archive_id']+'.json'), encode(self.j), state != 'PLANNED')
        self.r['state'] = state

    def publish_ref(self, src, ref, old):
        if 'resource_id' in ref:
            resource = Resource(self, ref['resource_id'], 'archive')
            check(resource.src == src, 'RESOURCE_MISMATCH')
            resource.register(ref)
        p = src.with_name(src.name+'.archive-ref')
        self.r['ref_path'] = str(p)
        current = read_ref(p) if exists(p) else None
        if current != ref:
            check(current == old, 'REF_CONFLICT')
            if old:
                backup = src.with_name(src.name+'.'+old['archive_id']+'.archive-ref')
                if exists(backup):
                    check(read_ref(backup) == old, 'REF_CONFLICT')
                else:
                    write(backup, encode(old))
            write(p, encode(ref), bool(old))
        self.index(ref)
        self.transition('REFERENCED')

    def prepare(self, args):
        src = path(args.source)
        root, rule = self.route(src,sqlite=bool(args.sqlite))
        intent = getattr(args,'intent','backup')
        self.r.update(intent=intent)
        cleanup = args.operation=='archive' and intent=='cleanup'
        if cleanup:
            self.recheck_policy()
            check(args.sealed,'SEAL_REQUIRED')
            check(args.sqlite!='online','ONLINE_BACKUP_ONLY')
            check(not exists(src.with_name(src.name+'.archive-ref')),'EXISTING_REF')
        elif args.operation=='archive':
            check(not getattr(args,'sealed',False) and not getattr(args,'consumers_guarded',False),
                  'CLEANUP_INTENT_REQUIRED')
        source = src
        payload = {}
        seal = {}
        with ExitStack() as stack:
            stack.enter_context(scoped.locks(self,src))
            if args.sqlite:
                if args.sqlite=='exact':
                    initial, validate, _ = stack.enter_context(database.exclusive(src))
                    seal = dict(db_stamp=initial)
                else:
                    source = Path(stack.enter_context(tempfile.TemporaryDirectory()))/'backup'
                    database.backup(src,source)
                    self.r['backup_staging_bytes'] = source.stat().st_size
                payload = database.describe(source,args.sqlite)
                if args.sqlite=='exact':
                    validate()
            elif args.select or args.from_commit:
                payload = selection.describe(src,args.select)
            if payload:
                self.r['payload']=payload
            blocks = self.evict_blocks(rule,src,payload)
            decision = value.assess(self,args,src,root,payload,blocks)
            if decision and decision not in blocks:
                blocks.append(decision)
            if args.operation=='inspect':
                info = scan(source,selected=payload.get('files'))
                self.r.update(info,state='INSPECTED',estimated_reclaimable_bytes=info['allocated_bytes'])
                self.r['blockers']=blocks
                self.r['cleanup_eligible']=not blocks
                if self.r['blockers']:
                    self.r['estimated_reclaimable_bytes']=0
                return
            if decision=='USE_PROJECT_CLEANUP':
                check(False,decision)
            if cleanup:
                if blocks:
                    check(False,blocks[0])
                check('commit_sha256' not in payload or args.consumers_guarded,'CONSUMER_GUARD_REQUIRED')
                scoped.authorize(self,src,self.store(rule['backend']),payload)
            elif decision:
                online = args.sqlite=='online' and not getattr(args,'value',None)
                check(online,'RELEASE_SCOPE_DENIED' if 'RELEASE_SCOPE_DENIED' in blocks else decision)
            if payload.get('type')!='sqlite-online' and scoped.entry(self,src):
                check('RELEASE_SCOPE_DENIED' not in blocks,
                      'RELEASE_SCOPE_DENIED')
            self.archive(args,src,root,rule,source,payload,seal)
            if args.sqlite=='exact':
                validate()
        if cleanup:
            args.dry_run = False
            self.evict(args,self.j['archive_id'])

    def archive(self, args, src, root, rule, source, payload, seal):
        p = src.with_name(src.name+'.archive-ref')
        old = read_ref(p) if exists(p) else None
        managed = {}
        if args.resource:
            resource = Resource(self, args.resource, 'archive')
            check(resource.src == src, 'RESOURCE_MISMATCH')
            head = resource.log.current
            if old and old.get('resource_id'):
                check(old['resource_id'] == args.resource and old['archive_id'] == head,
                      'HISTORY_CONFLICT')
            elif old:
                check(not head, 'HISTORY_CONFLICT')
            if head:
                resource.verify(head)
            resource.log.store.check_events()
            managed = dict(resource_id=args.resource, supersedes=head)
        else:
            check(not (old and old.get('resource_id')) and
                  all(r['source'] != src for r in self.resources.values()), 'RESOURCE_REQUIRED')
        if old:
            previous = self.tx/(old['archive_id']+'.json')
            check(old['backend'] == rule['backend'], 'REF_CONFLICT')
            if previous.exists():
                j = decode(previous.read_bytes())
                check(j['src'] == str(src) and j['ref'] == old, 'REF_CONFLICT')
            else:
                check(managed and old.get('resource_id') == args.resource, 'REF_CONFLICT')
            self.snapshot(old['backend'],old['archive_id']).manifest(old)
        check(args.reason.strip(), 'INVALID_ARGUMENT')
        for value in [args.reason,*args.tag]:
            check(not re.search(r'(?i)https?://\S*\?|(?:secret|password|token|access.key.id)\s*[:=]|LTAI\w{12,}',
                                value), 'SENSITIVE_METADATA')
            check(not any(secret in value for key,secret in os.environ.items()
                          if key.endswith(('_ACCESS_KEY_ID','_ACCESS_KEY_SECRET',
                                           'ARCHIVE_MANAGER_TOKEN','ARCHIVE_MAINTENANCE_TOKEN','ARCHIVE_RELEASE_TOKEN')) and secret),
                  'SENSITIVE_METADATA')
        aid = 'arc_'+uuid.uuid4().hex
        snap = self.snapshot(rule['backend'],aid)
        check(not any(s in value for s in getattr(snap.store, '_sensitive', ())
                      for value in (args.reason, *args.tag)), 'SENSITIVE_METADATA')
        self.j = dict(archive_id=aid, src=str(src), backend=rule['backend'], sqlite=args.sqlite,
                      intent=self.r['intent'], owner=ownership.principal(), **seal,
                      storage_id=snap.store.sid, old=old)
        if getattr(args,'value',None):
            self.j.update(value=args.value,value_evidence=args.value_evidence)
        self.r.update(ref_path=str(p), next_action='recover --dry-run')
        self.transition('PLANNED')
        fields = dict(project=root.name, source=str(src.relative_to(root)),
                      original_name=src.name, reason=args.reason, tags=args.tag,
                      created_at=datetime.now(timezone.utc).isoformat(), **managed)
        if payload:
            fields['payload']=payload
        ref = snap.create(source, fields, self.transition)
        if 'commit_sha256' in payload:
            check(selection.commit(src)[0]==payload['commit_sha256'],'COMMIT_MISMATCH')
        self.publish_ref(src,ref,old)
        self.r.update(next_action='verify '+aid, archive_id=aid, **managed)

    def lifecycle(self, ref):
        rid = ref.get('resource_id')
        if not rid:
            return 'UNMANAGED'
        key = (ref['backend'], rid)
        if key not in self.logs:
            self.logs[key] = History(self.store(ref['backend']), rid)
        log = self.logs[key]
        check(log.store.sid == ref['storage_id'], 'STORAGE_MISMATCH')
        row = log.rows.get(ref['archive_id'])
        if not row:
            return 'UNREGISTERED'
        check(row['manifest_sha256'] == ref['manifest_sha256'], 'HISTORY_CONFLICT')
        return row['state']

    def lookup(self, value):
        if value.endswith('.archive-ref'):
            p = path(value)
            ref = read_ref(p)
            self.r['ref_path'] = str(p)
        else:
            aid = valid_id(value)
            ref = next((r for r in self.index(None) if r['archive_id']==aid), None)
            check(ref, 'NOT_INDEXED')
        return ref

    def resolve(self):
        ref = self.input_ref
        state = self.lifecycle(ref)
        self.r['lifecycle'] = state
        check(state not in ('PURGING','PURGED'), 'SNAPSHOT_RETIRED')
        snap = self.snapshot(ref['backend'],ref['archive_id'])
        return snap, ref

    def restore(self, args):
        snap, ref = self.resolve()
        check(args.to or self.r['ref_path'], 'TARGET_REQUIRED')
        dst = path(args.to or Path(self.r['ref_path']).with_name(ref['original_name']))
        data = ref.get('payload',{})
        db = data.get('type') in ('sqlite-exact','sqlite-online')
        self.route(dst, ref['backend'],sqlite=db)
        merge = data.get('type')=='selection' and not args.to and dst.is_dir()
        check(merge or not exists(dst), 'TARGET_EXISTS')
        if db:
            check(not database.companions(dst),'SQLITE_SIDECAR')
        m = snap.manifest(ref)
        token = uuid.uuid4().hex
        stage = dst.parent/('.archive-restore-'+token)
        intent = self.tx/('restore-'+token+'.json')
        write(intent,encode(dict(archive_id=snap.aid,target=str(dst),stage=str(stage))))
        self.r.update(state='RESTORING',target=str(dst),logical_bytes=m['logical_bytes'],
                      next_action='recover --dry-run')
        stage.mkdir(mode=0o700)
        try:
            temp = stage/'payload'
            snap.verify(m,temp)
            if db:
                check(database.integrity(temp)==data['checks'],'SQLITE_INTEGRITY')
                check(not database.companions(dst),'SQLITE_SIDECAR')
                self.r.update(payload=data)
            if merge:
                selection.merge(temp,dst,data)
            else:
                move(temp,dst)
            self.r.update(state='RESTORED',next_action=None)
            self.index(ref)
        finally:
            shutil.rmtree(stage)
            intent.unlink()
            sync(self.tx)

    def run(self, a):
        self.logs.clear()
        self.evidence = (getattr(a,'history_evidence',None) or '').strip()
        for note in (self.evidence,getattr(a,'value_evidence',None)):
            if not note:
                continue
            check(len(note)<=512 and note.isprintable()
                  and not re.search(r'(?i)https?://|secret|password|token|access.key|LTAI\w{12,}',note)
                  and not any(secret in note for name,secret in os.environ.items()
                              if secret and name.endswith(('_ACCESS_KEY_ID','_ACCESS_KEY_SECRET','_RELEASE_TOKEN',
                                                           '_MANAGER_TOKEN','_MAINTENANCE_TOKEN'))),
                  'SENSITIVE_METADATA')
        if a.operation == 'doctor':
            return self.dispatch(a)
        self.tx.mkdir(mode=0o700, parents=True, exist_ok=True)
        with locking.acquire(self, a):
            return self.dispatch(a)

    def dispatch(self, a):
        op = a.operation
        if op in ('history','trash','pin','unpin','prune','untrash','purge'):
            rid = a.resource
            if not rid:
                aid = valid_id(a.archive_id)
                rid = next((r.get('resource_id') for r in self.index(None)
                            if r['archive_id'] == aid), None)
            Resource(self, rid, op).run(a)
        elif op == 'doctor':
            self.r['history_projects'] = [p['project'] for p in self.scope.get('policies',[])
                                          if p.get('project_history') and p['owner_sha256']==ownership.principal()]
            self.r.update(state='CONFIGURED', storage_ids={b:self.store(b).sid for b in self.backends},
                          default_intent='backup', release_policies=[
                              p['name'] for p in self.scope.get('policies',[])
                              if p['owner_sha256']==ownership.principal()])
        elif op == 'shard-status':
            src = path(a.source)
            self.route(src)
            if a.count is None:
                selection.status(src,self.r)
            else:
                check(0 < a.count <= 10000,'INVALID_ARGUMENT')
                for i in range(a.count):
                    group=path(src/f'{i:03d}')
                    self.r.update(shard=i,state='CHECKING')
                    self.route(group)
                    selection.status(group,self.r)
                self.r.update(state='LOCAL',count=a.count)
        elif op in ('inspect','archive'):
            self.prepare(a)
        elif op == 'restore':
            if not a.to and a.source.endswith('.archive-ref'):
                f = path(a.source)
                dst = f.with_name(self.input_ref['original_name'])
                with scoped.locks(self,dst):
                    self.restore(a)
            else:
                self.restore(a)
        elif op in ('status','verify'):
            snap, ref = self.resolve()
            m = snap.manifest(ref)
            if op == 'verify':
                snap.verify(m)
            self.r.update(state='VERIFIED' if op=='verify' else 'COMMITTED',
                          logical_bytes=m['logical_bytes'], snapshot=ref)
        elif op == 'reindex':
            count = 0
            for aid in self.store(a.backend).ids():
                snap = self.snapshot(a.backend, aid)
                ref = ref_for(snap.manifest())
                if self.lifecycle(ref) in ('PURGED','PURGING'):
                    continue
                self.index(ref)
                count += 1
            self.r.update(state='INDEXED', count=count, archive_id=None)
        elif op == 'list':
            self.r.update(state='LISTED', items=[ref for ref in self.index(None)
                        if (not a.tag or a.tag in ref['tags']) and
                        self.lifecycle(ref) in ('ACTIVE','UNMANAGED')])
        elif op == 'evict':
            self.evict(a)
        elif op == 'recover':
            self.recover(a)

    def evict_blocks(self, rule, src, payload):
        blocks = []
        spec = self.backends[rule['backend']]
        permission = scoped.entry(self,src)
        grant = None
        if not permission:
            grant, blocker = ownership.decide(self,src,payload)
            if blocker:
                blocks.append(blocker)
        self.r['release_basis'] = 'exact' if permission else grant['name'] if grant else None
        self.r['history_evidence_required'] = bool(grant and grant.get('project_history'))
        if self.r['history_evidence_required'] and not self.evidence:
            blocks.append('HISTORY_EVIDENCE_REQUIRED')
        if (not rule['allow_evict'] or
                (spec['type']=='local' and spec.get('test_only') is not True) or
                ((spec['type']=='oss' or self.scope) and not permission and not grant and not blocks)):
            blocks.append('EVICTION_DISABLED')
        if payload.get('type')=='sqlite-online':
            blocks.append('ONLINE_BACKUP_ONLY')
        if permission and (permission['type'] != payload.get('type','file')
                           or permission.get('files') != payload.get('files')
                           or permission.get('commit_sha256') != payload.get('commit_sha256')
                           or ('sha256' in payload and permission.get('sha256')!=payload['sha256'])):
            blocks.append('RELEASE_SCOPE_DENIED')
        if rule['required_verified_copies'] > 1:
            blocks.append('INSUFFICIENT_COPIES')
        return blocks

    def evict(self, args, aid=None):
        aid = valid_id(aid or args.source)
        record = self.tx/(aid+'.json')
        check(record.is_file(), 'POLICY_DENIED')
        self.j = j = decode(record.read_bytes())
        check(j['archive_id'] == aid and j['state']=='REFERENCED', 'POLICY_DENIED')
        src = path(j['src'])
        with scoped.locks(self,src):
            self.evict_locked(args,aid,src,j)

    def evict_locked(self,args,aid,src,j):
        from .release import cleanup
        payload = j['ref'].get('payload',{})
        ref = src.with_name(src.name+'.archive-ref')
        self.r.update(archive_id=aid, ref_path=str(ref), state='REFERENCED',
                      next_action='recover --dry-run', logical_bytes=j['ref']['logical_bytes'])
        _, rule = self.route(src,j['backend'],sqlite=payload.get('type','').startswith('sqlite-'))
        self.recheck_policy()
        for block in self.evict_blocks(rule,src,payload):
            check(False,block)
        policy = bool(self.scope and not scoped.entry(self,src))
        self.r.update(intent='cleanup', archive_intent=j.get('intent','legacy'))
        if policy:
            check(getattr(args,'intent',None)=='cleanup','CLEANUP_INTENT_REQUIRED')
            check(not j.get('owner') or j['owner']==ownership.principal(),'OWNER_MISMATCH')
            j.update(release_owner=ownership.principal(),release_basis=self.r['release_basis'])
            if self.r['history_evidence_required']:
                j['history_evidence']=self.evidence
        check(args.sealed or args.dry_run, 'SEAL_REQUIRED')
        check(read_ref(ref)==j['ref'], 'REF_CONFLICT')
        check(self.lifecycle(j['ref']) in ('ACTIVE','UNMANAGED'), 'SNAPSHOT_RETIRED')
        snap = self.snapshot(j['backend'],aid)
        scoped.authorize(self,src,snap.store,payload)
        manifest = snap.manifest(j['ref'])
        if policy or getattr(args,'intent',None)=='cleanup':
            with tempfile.TemporaryDirectory() as folder:
                probe = Path(folder)/'probe'
                snap.verify(manifest,probe)
                if payload.get('type')=='sqlite-exact':
                    check(database.integrity(probe)==payload['checks'],'SQLITE_INTEGRITY')
            self.r['restore_verified']=True
        else:
            snap.verify(manifest)
        check(scan(src,selected=payload.get('files'))['fingerprint']==j['fingerprint'], 'SOURCE_CHANGED')
        self.recheck_policy()
        self.route(src,j['backend'],sqlite=payload.get('type','').startswith('sqlite-'))
        if policy:
            grant,blocker=ownership.decide(self,src,payload)
            check(grant,blocker or 'RELEASE_SCOPE_DENIED')
        check(read_ref(ref)==j['ref'],'REF_CONFLICT')
        if payload:
            before = shutil.disk_usage(src.parent).free
            scoped.release(self,src,src.with_name('.archive-'+aid),snap,args)
            if not args.dry_run:
                self.r.update(free_bytes_delta=shutil.disk_usage(src.parent).free-before,next_action=None)
            return
        if policy or not hasattr(snap.store,'root'):
            database.idle([src])
        if args.dry_run:
            self.r.update(state='DRY_RUN',next_action='confirm stopped producers and dependencies')
            return
        q = src.with_name('.archive-'+aid)
        before = shutil.disk_usage(src.parent).free
        self.transition('QUARANTINING',quarantine=str(q))
        move(src,q)
        self.transition('QUARANTINED')
        try:
            if policy:
                database.idle([q])
                self.recheck_policy()
                check(not exists(src) and read_ref(ref)==j['ref'],'REF_CONFLICT')
            cleanup(q,j['fingerprint'],self.limit,self.transition,self.r)
        except Exception:
            if j['state']=='QUARANTINED' and not exists(src):
                move(q,src)
                self.transition('REFERENCED')
            raise
        self.transition('EVICTED')
        self.r.update(free_bytes_delta=shutil.disk_usage(src.parent).free-before,
                      next_action=None)

    def recheck_policy(self):
        check(self.configuration==(self.config/'config.yaml').read_text(),'POLICY_CHANGED')
        if self.scope:
            check(scoped.load(self.config)==self.scope,'POLICY_CHANGED')

    def recover_one(self, dry):
        j = self.j
        state, aid = j['state'], valid_id(j['archive_id'])
        src = path(j['src'])
        payload = j.get('ref',{}).get('payload',{})
        self.route(src, j['backend'],sqlite=bool(j.get('sqlite')) or payload.get('type','').startswith('sqlite-'))
        ref = src.with_name(src.name+'.archive-ref')
        q = src.with_name('.archive-'+aid)
        if state in ('QUARANTINING','QUARANTINED'):
            if payload:
                with scoped.locks(self,src):
                    scoped.rollback(src,j,q,dry)
                    if not dry:
                        self.transition('REFERENCED')
                return 'ROLLBACK'
            check(j['quarantine']==str(q) and exists(q) != exists(src), 'ROLLBACK_CONFLICT')
            check(scan(q if exists(q) else src)['fingerprint']==j['fingerprint'], 'SOURCE_CHANGED')
            if not dry:
                if exists(q):
                    move(q,src)
                self.transition('REFERENCED')
            return 'ROLLBACK'
        if state=='CLEANING':
            return 'RESTORE_TO_NEW_PATH'
        if state in ('PLANNED','UPLOADING'):
            return 'RESTART_ARCHIVE'
        if state in ('VERIFIED','COMMITTED','REFERENCED','EVICTED'):
            if self.lifecycle(j['ref']) in ('TRASHED','PURGING','PURGED'):
                return 'RETIRED'
            current = read_ref(ref) if exists(ref) else None
            if current == j['ref'] and state in ('REFERENCED','EVICTED'):
                return 'OK'
            if current and current != j['old'] and current != j['ref']:
                check(state in ('REFERENCED','EVICTED'), 'REF_CONFLICT')
                backup = src.with_name(src.name+'.'+aid+'.archive-ref')
                check(read_ref(backup)==j['ref'], 'REF_CONFLICT')
                return 'SUPERSEDED'
            backup = src.with_name(src.name+'.'+aid+'.archive-ref')
            if exists(backup) and read_ref(backup)==j['ref'] and not current:
                return 'SUPERSEDED'
            snap = self.snapshot(j['backend'],aid)
            if state == 'VERIFIED':
                try:
                    snap.small('COMMITTED')
                except FileNotFoundError:
                    return 'RESTART_ARCHIVE'
            snap.verify(snap.manifest(j['ref']))
            if not dry:
                if state=='EVICTED':
                    write(ref,encode(j['ref']))
                    self.index(j['ref'])
                else:
                    self.publish_ref(src,j['ref'],j['old'])
            return 'REPAIR_REF'
        check(False,'INVALID_TRANSACTION')

    def recover(self,args):
        from .fs import Failure
        items = self.r['items'] = []
        failed = False
        for p in sorted(self.tx.glob('*.json')):
            row = dict(archive_id=p.stem)
            items.append(row)
            try:
                self.j = decode(p.read_bytes())
                if p.name.startswith('restore-'):
                    row.update(self.j,action='CHECK_RESTORE_TARGET_AND_STAGE')
                    failed = True
                    continue
                check(self.j['archive_id']==p.stem,'INVALID_TRANSACTION')
                row.update(source=self.j['src'], quarantine=self.j.get('quarantine'),
                           state=self.j['state'])
                row['action'] = self.recover_one(args.dry_run)
                if row['action']=='RESTORE_TO_NEW_PATH':
                    failed = True
            except Exception as exc:
                row['action'] = str(exc) if isinstance(exc,Failure) else 'MANUAL_REVIEW'
                failed = True
        self.r.update(state='DRY_RUN' if args.dry_run else 'REVIEW_REQUIRED' if failed else 'CHECKED',
                      archive_id=None,ref_path=None)
        check(not failed,'RECOVERY_REQUIRED')
