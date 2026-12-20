"""Immutable resource history. The index and caller-supplied IDs convey no authority."""
import hmac
import io
import math
import os
from pathlib import Path
import re
import time

from .fs import Failure, check, decode, digest, encode, exists, path
from .snapshot import RESOURCE, read_ref, ref_for, valid_id

MONTH = 30 * 86400
DEFAULTS = dict(keep_last=2, min_age_seconds=MONTH, trash_seconds=MONTH,
                allow_agent_prune=False, active_refs=[])


def policies(engine, configured):
    out = {}
    sources = set()
    for rid, raw in configured.items():
        check(RESOURCE.fullmatch(rid) and isinstance(raw, dict), 'CONFIG_INVALID')
        check(set(raw) <= set(DEFAULTS) | {'source', 'storage_id', 'manager_sha256',
                                           'maintenance_sha256'}, 'CONFIG_INVALID')
        rule = DEFAULTS | raw
        check(Path(rule['source']).expanduser().is_absolute(), 'CONFIG_INVALID')
        src = path(rule['source'])
        check(src not in sources, 'CONFIG_INVALID')
        sources.add(src)
        roots = [root for root in engine.routes if src.is_relative_to(root)]
        check(roots and src not in roots, 'CONFIG_INVALID')
        root = max(roots, key=lambda p: len(p.parts))
        for key in ('manager_sha256', 'storage_id', 'maintenance_sha256'):
            if key != 'maintenance_sha256' or key in rule:
                check(re.fullmatch('[a-f0-9]{64}', rule[key]), 'CONFIG_INVALID')
        check(rule['manager_sha256'] != rule.get('maintenance_sha256'), 'CONFIG_INVALID')
        for key in ('keep_last', 'min_age_seconds', 'trash_seconds'):
            check(type(rule[key]) is int and rule[key] >= int(key != 'min_age_seconds'),
                  'CONFIG_INVALID')
        check(type(rule['allow_agent_prune']) is bool and isinstance(rule['active_refs'], list),
              'CONFIG_INVALID')
        for aid in rule['active_refs']:
            valid_id(aid)
        out[rid] = dict(rule, source=src, root=root, backend=engine.routes[root]['backend'])
    return out


def authorize(rule, maintenance=False):
    name = 'MAINTENANCE' if maintenance else 'MANAGER'
    token = os.getenv('AGENT_ARCHIVE_' + name + '_TOKEN', '')
    expected = rule.get(name.lower() + '_sha256', '')
    check(len(token) >= 32 and hmac.compare_digest(digest(token.encode()), expected),
          'POLICY_DENIED')


class History:
    def __init__(self, store, rid):
        check(RESOURCE.fullmatch(rid), 'INVALID_RESOURCE')
        self.store = store
        self.rid = rid
        self.prefix = f'v1/resources/{rid}/events/'
        self.rows = {}
        self.seq = self.last_time = 0
        self.previous = ''
        for key in store.event_keys(self.prefix):
            check(key == self.next_key(), 'HISTORY_CONFLICT')
            self.apply(self.read(key))

    def next_key(self):
        return self.prefix + f'{self.seq + 1:016d}.json'

    def read(self, key):
        with self.store.get(key) as stream:
            raw = stream.read(65537)
        check(len(raw) <= 65536, 'HISTORY_CONFLICT')
        return decode(raw)

    @property
    def current(self):
        return next(reversed(self.rows), '')

    def apply(self, event):
        check(event['previous'] == self.previous and event['sequence'] == self.seq + 1
              and event['storage_id'] == self.store.sid and event['resource_id'] == self.rid
              and type(event['at']) is int and event['at'] >= self.last_time, 'HISTORY_CONFLICT')
        aid = valid_id(event['archive_id'])
        op = event['op']
        if op == 'ADD':
            check(aid not in self.rows and event['supersedes'] == self.current, 'HISTORY_CONFLICT')
            self.rows[aid] = dict(archive_id=aid, supersedes=self.current, version=len(self.rows)+1,
                                  manifest_sha256=event['manifest_sha256'], added=event['at'],
                                  logical_bytes=event['logical_bytes'], pinned=False, state='ACTIVE')
        else:
            row = self.rows.get(aid)
            check(row and row['manifest_sha256'] == event['manifest_sha256'], 'HISTORY_CONFLICT')
            state = row['state']
            if op in ('PIN','UNPIN'):
                check(state == 'ACTIVE', 'HISTORY_CONFLICT')
                row['pinned'] = op == 'PIN'
            elif op == 'TRASH':
                check(state == 'ACTIVE' and aid != self.current and not row['pinned']
                      and event['until'] > event['at'], 'HISTORY_CONFLICT')
                row.update(state='TRASHED', trashed_at=event['at'], until=event['until'])
            elif op == 'UNTRASH':
                check(state == 'TRASHED', 'HISTORY_CONFLICT')
                row.update(state='ACTIVE')
                del row['until'], row['trashed_at']
            elif op == 'PURGING':
                check(state == 'TRASHED' and event['at'] >= row['until'], 'HISTORY_CONFLICT')
                row.update(state='PURGING')
            else:
                check(op == 'PURGED' and state == 'PURGING', 'HISTORY_CONFLICT')
                row.update(state='PURGED')
        self.last_time = event['at']
        self.previous = digest(encode(event))
        self.seq += 1

    def append(self, op, aid, **details):
        now = int(time.time())
        check(now >= self.last_time, 'CLOCK_ROLLBACK')
        if op == 'TRASH':
            details['until'] = math.ceil(time.time()) + details.pop('seconds')
        if op != 'ADD':
            details['manifest_sha256'] = self.rows[aid]['manifest_sha256']
        event = dict(storage_id=self.store.sid, resource_id=self.rid, previous=self.previous,
                     sequence=self.seq+1, at=now, archive_id=aid, op=op, **details)
        key = self.next_key()
        raw = encode(event)
        self.store.check_events()
        try:
            self.store.put(key, io.BytesIO(raw), len(raw))
        except (FileExistsError, Failure) as exc:
            if isinstance(exc, Failure) and str(exc) != 'OBJECT_EXISTS':
                raise
            raise Failure('HISTORY_CONFLICT') from None
        check(self.read(key) == event, 'HISTORY_CONFLICT')
        self.apply(event)


class Resource:
    def __init__(self, engine, rid, action):
        check(rid in engine.resources, 'POLICY_DENIED')
        self.engine = engine
        self.rule = rule = engine.resources[rid]
        self.result = engine.r
        self.result['resource_id'] = rid
        if action not in ('history', 'trash'):
            authorize(rule, action == 'purge')
            if action in ('prune', 'purge'):
                check(rule['allow_agent_prune'], 'POLICY_DENIED')
        self.src = rule['source']
        engine.route(self.src, rule['backend'])
        store = engine.store(rule['backend'])
        check(store.sid == rule['storage_id'], 'STORAGE_MISMATCH')
        self.log = History(store, rid)
        self.rows = self.log.rows

    def check_binding(self, m, sha):
        check(m['resource_id'] == self.log.rid and m['storage_id'] == self.log.store.sid
              and m['backend'] == self.rule['backend'] and m['project'] == self.rule['root'].name
              and m['source'] == str(self.src.relative_to(self.rule['root']))
              and m['original_name'] == self.src.name and digest(encode(m)) == sha,
              'RESOURCE_MISMATCH')

    def register(self, ref):
        aid = ref['archive_id']
        sha = ref['manifest_sha256']
        if aid in self.rows:
            check(aid == self.log.current and self.rows[aid]['manifest_sha256'] == sha,
                  'HISTORY_CONFLICT')
            return
        check(ref['supersedes'] == self.log.current, 'HISTORY_CONFLICT')
        self.check_binding(self.engine.snapshot(ref['backend'], aid).manifest(ref), sha)
        self.log.append('ADD', aid, manifest_sha256=sha, supersedes=ref['supersedes'],
                        logical_bytes=ref['logical_bytes'])

    def verify(self, aid, full=False):
        snap = self.engine.snapshot(self.rule['backend'], aid)
        m = snap.manifest()
        row = self.rows[aid]
        self.check_binding(m, row['manifest_sha256'])
        check(m['supersedes'] == row['supersedes'], 'HISTORY_CONFLICT')
        if full:
            snap.verify(m)

    def blockers(self, row, purge, newer):
        rule = self.rule
        aid = row['archive_id']
        now = int(time.time())
        blocked = []
        if newer < rule['keep_last']:
            blocked.append('KEEP_LAST')
        if row['pinned']:
            blocked.append('PINNED')
        if aid in rule['active_refs']:
            blocked.append('ACTIVE_REFERENCE')
        if now < row['added'] + rule['min_age_seconds']:
            blocked.append('TOO_YOUNG')
        if purge and now < max(row['until'], row['trashed_at'] + rule['trash_seconds']):
            blocked.append('GRACE_PERIOD')
        return blocked

    def purge(self, row):
        aid = row['archive_id']
        if row['state'] == 'TRASHED':
            self.verify(aid, full=True)
            self.log.append('PURGING', aid)
        # The immutable Manifest survives cleanup. Recheck it even on a resumed purge.
        snap = self.engine.snapshot(self.rule['backend'], aid)
        m = snap.small('manifest.json')
        self.check_binding(m, row['manifest_sha256'])
        check(ref_for(m)['archive_id'] == aid and m['file_count'] >= 0)
        snap.store.check_events()
        snap.store.remove(snap.prefix + 'COMMITTED')
        for n in range(1, m['file_count'] + 1):
            snap.store.remove(snap.prefix + f'objects/{n:08d}')
        snap.store.remove(snap.prefix + 'inventory.jsonl')
        self.log.append('PURGED', aid)

    def run(self, args):
        op = args.operation
        self.result.update(current=self.log.current, items=[])
        if op in ('history', 'trash'):
            for row in self.rows.values():
                if op == 'history' or row['state'] in ('TRASHED','PURGING'):
                    aid = row['archive_id']
                    m = self.engine.snapshot(self.rule['backend'], aid).small('manifest.json')
                    self.check_binding(m, row['manifest_sha256'])
                    check(m['archive_id'] == aid and m['supersedes'] == row['supersedes'])
                    self.result['items'].append(dict(row, current=aid == self.log.current,
                        reason=m['reason'], tags=m['tags'], created_at=m['created_at'],
                        active_reference=aid in self.rule['active_refs']))
            self.result['archive_id'] = None
            self.result.update(state='LISTED')
            return
        if op in ('pin','unpin','untrash'):
            aid = valid_id(args.archive_id)
            row = self.rows.get(aid)
            check(row, 'RESOURCE_MISMATCH')
            check(row['state'] == ('TRASHED' if op == 'untrash' else 'ACTIVE'), 'INVALID_STATE')
            self.verify(aid, full=op == 'untrash')
            if op == 'untrash' or row['pinned'] != (op == 'pin'):
                self.log.append(op.upper(), aid)
            self.result.update(state=row['state'], pinned=row['pinned'])
            return
        purge = op == 'purge'
        targets = []
        # A pending publication or a restored older workspace must not lose its live Ref.
        current_ref = self.src.with_name(self.src.name + '.archive-ref')
        if exists(current_ref):
            ref = read_ref(current_ref)
            check(self.log.current and ref['archive_id'] == self.log.current
                  and ref['manifest_sha256'] == self.rows[self.log.current]['manifest_sha256'],
                  'REF_CONFLICT')
        active = [a for a,r in self.rows.items() if r['state'] == 'ACTIVE']
        newer = len(active)
        for row in self.rows.values():
            newer -= row['state'] == 'ACTIVE'
            if row['state'] not in (('TRASHED','PURGING') if purge else ('ACTIVE',)):
                continue
            blocks = self.blockers(row, purge, newer)
            item = dict(archive_id=row['archive_id'], blockers=blocks, eligible=not blocks,
                        logical_bytes=row['logical_bytes'], state=row['state'])
            self.result['items'].append(item)
            if not blocks:
                targets.append((row,item))
        self.result.update(count=len(targets), logical_bytes=sum(r['logical_bytes'] for r,_ in targets))
        if targets and not args.dry_run:
            for aid in active[-self.rule['keep_last']:]:
                self.verify(aid, full=True)
            for row,item in targets:
                aid = row['archive_id']
                if purge:
                    self.purge(row)
                else:
                    self.verify(aid)
                    self.log.append('TRASH', aid, seconds=self.rule['trash_seconds'])
                    item['until'] = row['until']
                item['state'] = row['state']
        self.result.update(archive_id=None, state='DRY_RUN' if args.dry_run else
                           ('PURGED' if purge else 'TRASHED') if targets else 'NO_CHANGE')
