"""User-owned, digest-bound release permissions and recoverable file-set moves."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import stat

from . import database, selection, ownership
from .fs import check, exists, move, path, scan, sync
from .projects import overlaps, unique
from .snapshot import read_ref


def load(config):
    p = config/'release.json'
    st = p.lstat()
    check(stat.S_ISREG(st.st_mode) and st.st_uid==os.getuid() and st.st_nlink==1
          and not st.st_mode & 0o077, 'CONFIG_INVALID')
    scope = json.loads(p.read_bytes(),object_pairs_hook=unique)
    check(scope['version']==1 and isinstance(scope['entries'],dict),'CONFIG_INVALID')
    ownership.validate(scope.get('policies',[]))
    return scope


def entry(engine, src):
    return engine.scope.get('entries',{}).get(str(src))


def protected(engine, src):
    for blocked in engine.scope.get('project_managed',[]):
        if overlaps(src, Path(blocked)):
            engine.r.update(project_policy=dict(decision='project',managed_by='experiment-helper',
                                                reason='evidence_hold'))
            check(False,'PROJECT_MANAGED')


def locks(engine, src):
    return selection.locks([Path(p) for p in (entry(engine,src) or {}).get('locks',[])])


def authorize(engine, src, store, data):
    rule = entry(engine,src)
    if not rule and engine.scope:
        grant, blocker = ownership.decide(engine,src,data)
        check(grant,blocker or 'RELEASE_SCOPE_DENIED')
        check(engine.scope['storage_id']==store.sid,'STORAGE_MISMATCH')
        if not hasattr(store,'root'):
            store.check_release()
        return
    if not rule and hasattr(store, 'root') and not engine.scope:
        return
    check(rule and engine.scope['storage_id']==store.sid,'RELEASE_SCOPE_DENIED')
    check(rule['type']==data.get('type','file'),'RELEASE_SCOPE_DENIED')
    if rule['type']=='selection':
        check(rule['files']==data['files'] and
              rule.get('commit_sha256')==data.get('commit_sha256'),'RELEASE_SCOPE_DENIED')
    else:
        check(rule['type'] in ('sqlite-exact','file') and
              database.file_sha(src)==rule['sha256'],'RELEASE_SCOPE_DENIED')
    if not hasattr(store,'root'):
        store.check_release()


def members(src, journal, q):
    data = journal['ref'].get('payload',{})
    if data.get('type')=='selection':
        selection.names_ok(data['files'])
        return [(src/n,q/n,sha,False) for n,sha in data['files'].items()]
    items = [(src,q/'payload',data['sha256'],False)]
    for suffix, side in journal['db_stamp']['sides'].items():
        check(suffix in ('-shm','-wal'),'INVALID_TRANSACTION')
        items.append((src.with_name(src.name+suffix),q/('payload'+suffix),side['sha256'],True))
    return items


def same(p, sha, stamp):
    check(database.stamp(p)[:4]==stamp[:4] and database.file_sha(p)==sha,'SOURCE_CHANGED')


def rollback(src, journal, q, dry):
    items = members(src,journal,q)
    check(journal['quarantine']==str(q) and not q.is_symlink(),'ROLLBACK_CONFLICT')
    if exists(q):
        check({p.name for p in q.iterdir()} <= {p.name for _,p,_,_ in items},'ROLLBACK_CONFLICT')
    for original, saved, sha, _ in items:
        check(exists(original)!=exists(saved),'ROLLBACK_CONFLICT')
        same(saved if exists(saved) else original,sha,journal['identities'][saved.name])
    if not dry:
        for original,saved,_,_ in reversed(items):
            if exists(saved):
                move(saved,original)
                sync(q)
        if exists(q):
            q.rmdir()
            sync(q.parent)
        # rename changes ctime and the containing directory's mtime. Rebind only
        # after checking every original inode and digest against the saved plan.
        data = journal['ref']['payload']
        if 'commit_sha256' in data:
            check(selection.commit(src)[0]==data['commit_sha256'],'COMMIT_MISMATCH')
        if data['type']=='sqlite-exact':
            journal['db_stamp']=database.stopped(src)
        journal['fingerprint']=scan(src,selected=data.get('files'))['fingerprint']


def release(engine, src, q, snap, args):
    j = engine.j
    data = j['ref']['payload']
    check(data['type'] in ('selection','sqlite-exact'),'ONLINE_BACKUP_ONLY')
    items = members(src,j,q)
    db = data['type']=='sqlite-exact'
    guard = database.exclusive(src) if db else nullcontext()
    with guard as held:
        if db:
            initial, validate, child = held
            check(initial==j['db_stamp'],'SOURCE_CHANGED')
            check(database.integrity(src)==data['checks'],'SQLITE_INTEGRITY')
        else:
            if 'commit_sha256' in data:
                check(args.dry_run or args.consumers_guarded,'CONSUMER_GUARD_REQUIRED')
                check(selection.commit(src)[0]==data['commit_sha256'],'COMMIT_MISMATCH')
            database.idle([p for p,_,_,_ in items])
        stamps = {s.name:database.stamp(p) for p,s,_,_ in items}
        for p,s,sha,_ in items:
            same(p,sha,stamps[s.name])
        if args.dry_run:
            engine.r.update(state='DRY_RUN', next_action='confirm stopped producers and dependencies')
            return
        check(not exists(q),'TARGET_EXISTS')
        if db:
            validate()
        engine.transition('QUARANTINING', quarantine=str(q), identities=stamps)
        q.mkdir(mode=0o700)
        sync(q.parent)
        try:
            for original,saved,_,_ in items:
                check(database.stamp(original)==stamps[saved.name],'SOURCE_CHANGED')
                move(original,saved)
                sync(original.parent)
            engine.transition('QUARANTINED')
            check(set(stamps)=={p.name for p in q.iterdir()},'SOURCE_CHANGED')
            for _,saved,sha,_ in items:
                same(saved,sha,stamps[saved.name])
            database.idle([s for _,s,_,_ in items], (child.pid,) if db else ())
            check(read_ref(Path(engine.r['ref_path']))==j['ref'],'REF_CONFLICT')
            if 'commit_sha256' in data:
                check(selection.commit(src)[0]==data['commit_sha256'],'COMMIT_MISMATCH')
            if db:
                check(child.poll() is None and not database.companions(src),'SOURCE_CHANGED')
            check(not any(exists(p) for p,_,_,_ in items),'ROLLBACK_CONFLICT')
            engine.recheck_policy()
        except Exception:
            rollback(src,j,q,False)
            engine.transition('REFERENCED')
            raise
        engine.transition('CLEANING')
        for original,saved,sha,retain in items:
            if retain:
                continue
            check(not exists(original),'ROLLBACK_CONFLICT')
            if db:
                check(child.poll() is None and not database.companions(src),'SOURCE_CHANGED')
            same(saved,sha,stamps[saved.name])
            saved.unlink()
            sync(q)
        retained = [str(s) for _,s,_,keep in items if keep]
        check(sorted(str(p) for p in q.iterdir())==sorted(retained),'SOURCE_CHANGED')
        if retained:
            engine.r['retained_sidecars']=retained
        else:
            q.rmdir()
            sync(q.parent)
        engine.transition('EVICTED',retained_sidecars=retained)
