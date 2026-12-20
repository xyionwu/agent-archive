"""Retention triage. No result of this module authorizes deletion."""
import os
from pathlib import Path
import re

from . import database, ownership
from .fs import Failure, exists


DROP = ('cheap-rebuild','redownload','verified-duplicate','temporary','expired-log')
KEEP = ('unique','expensive','audit','reuse','requested-backup')
CHOICES = DROP + KEEP + ('active','unknown')
HINT = re.compile(r'(^|[./ _-])(cache[s]?|__pycache__|scratch|tmp|temp|temporary|'
                  r'build|intermediate[s]?|debug|logs?|duplicates?|copies|copy|'
                  r'缓存|临时|中间产物)([./ _-]|$)')
SOURCE = re.compile(r'\.(py|sh|js|ts|go|java|rs|cpp|c|h|pem|key|toml|ini|env|yaml|yml)(\.|$)')
BLOCKED = {'PROTECTED_ARTIFACT','ACTIVE_ARTIFACT','TRACKED_OR_UNKNOWN',
           'RELEASE_SCOPE_DENIED','OWNER_MISMATCH','AMBIGUOUS_OWNER'}
ACTION = dict(DISPOSABLE='project_native_cleanup', ARCHIVABLE='archive_or_reuse',
              PROTECTED='retain', REVIEW='review_and_retain')


def signals(src, root, payload):
    """Look for mixed content as well as hints in the supplied root."""
    def names():
        yield str(src.relative_to(root))
        if payload.get('files'):
            yield from payload['files']
        elif src.is_dir():
            def fail(exc):
                raise exc
            for _,dirs,files in os.walk(src,onerror=fail):
                yield from dirs
                yield from files
    hints=set()
    for name in names():
        n=name.casefold()
        if HINT.search(n):
            hints.add('TRANSIENT_HINT')
        if any(ownership.PROTECTED.search(part) or SOURCE.search(part) for part in Path(n).parts):
            hints.add('PROTECTED_NAME')
    return hints


def assess(engine, args, src, root, payload, blocks):
    facts=set(getattr(args,'value',[]) or [])
    note=getattr(args,'value_evidence',None)
    hints=signals(src,root,payload)
    project=engine.r['history_evidence_required']
    prior=exists(src.with_name(src.name+'.archive-ref'))
    backup=args.operation=='archive' and getattr(args,'intent','backup')=='backup'
    def result(category,reason):
        engine.r.update(classification=category, classification_reasons=[reason,*sorted(hints),*sorted(facts)],
                        recommendation=ACTION[category], direct_delete_authorized=False)
        return {'DISPOSABLE':'USE_PROJECT_CLEANUP','REVIEW':'VALUE_REVIEW_REQUIRED',
                'PROTECTED':'PROTECTED_ARTIFACT'}.get(category)

    if 'active' in facts or 'PROTECTED_NAME' in hints:
        return result('PROTECTED','PROTECTED_OR_ACTIVE')
    if BLOCKED.intersection(blocks) or payload.get('type')=='sqlite-online':
        # The existing online backup operation may copy a consistent view,
        # but the source itself is always protected from release.
        return result('PROTECTED','SOURCE_PROTECTED')
    if 'unknown' in facts or (facts.intersection(DROP) and facts.intersection(KEEP)):
        return result('REVIEW','UNCERTAIN_OR_CONFLICTING')
    if facts and not (note or '').strip():
        return result('REVIEW','VALUE_EVIDENCE_REQUIRED')
    if facts.intersection(DROP):
        if prior or payload or not src.is_file() or engine.r['release_basis']=='exact':
            return result('REVIEW','CHECK_REFERENCES_OR_GROUP')
        if (set(blocks)-{'NATIVE_CLEANUP_ONLY','EVICTION_DISABLED'} or not engine.evidence
                or ownership.tracked(root,[src])):
            return result('REVIEW','CHECK_AUTHORITY_AND_DEPENDENCIES')
        try:
            database.regular(src)
            database.idle([src])
        except Failure as exc:
            return result('PROTECTED',str(exc))
        return result('DISPOSABLE','CONFIRMED_LOW_VALUE')
    if 'NATIVE_CLEANUP_ONLY' in blocks:
        return result('REVIEW','CHECK_NATIVE_CLEANUP')
    if facts.intersection(KEEP):
        if 'requested-backup' in facts and args.intent=='cleanup':
            return result('REVIEW','BACKUP_ONLY')
        if 'requested-backup' in facts:
            blocks.append('BACKUP_ONLY')
        if hints and src.is_dir() and not payload and 'requested-backup' not in facts:
            return result('REVIEW','SPLIT_MIXED_TREE')
        return result('ARCHIVABLE','RETENTION_EVIDENCE')
    if hints:
        return result('REVIEW','CHECK_REBUILD_AND_RETENTION')
    if project:
        return result('REVIEW','VALUE_EVIDENCE_REQUIRED')
    if engine.r['release_basis'] or backup:
        return result('ARCHIVABLE','SPECIFIC_GRANT_OR_BACKUP')
    return result('REVIEW','UNKNOWN_VALUE')
