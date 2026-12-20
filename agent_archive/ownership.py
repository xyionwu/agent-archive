"""User-granted responsibilities. Project input can restrict, never grant."""
from fnmatch import fnmatchcase
import hmac
import os
from pathlib import Path
import re
import subprocess

from .fs import check, digest, path
from .projects import overlaps


def principal():
    token = os.getenv('AGENT_ARCHIVE_RELEASE_TOKEN', '')
    if token:
        return digest(('token:'+token).encode()) if len(token) >= 32 else None
    thread = os.getenv('CODEX_THREAD_ID', '')
    if re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', thread):
        return digest(('codex:'+thread).encode())


def validate(policies):
    check(isinstance(policies,list),'CONFIG_INVALID')
    names = set()
    for p in policies:
        check(isinstance(p,dict) and set(p)-{'project_history'}=={'name','owner_sha256','project','rules'}
              and type(p.get('project_history',False)) is bool
              and re.fullmatch('[a-z0-9_-]{1,64}',p['name']) and p['name'] not in names
              and re.fullmatch('[0-9a-f]{64}',p['owner_sha256'])
              and Path(p['project']).is_absolute() and str(path(p['project'])) == p['project']
              and isinstance(p['rules'],list) and (p['rules'] or p.get('project_history')),'CONFIG_INVALID')
        names.add(p['name'])
        for rule in p['rules']:
            check(isinstance(rule,dict) and rule.get('type') in ('selection','file','sqlite-exact')
                  and set(rule) == ({'type','path','members'} if rule['type']=='selection'
                                   else {'type','path'}),'CONFIG_INVALID')
            parts = rule['path'].split('/')
            check(len(parts)>1 and not any(c in parts[0] for c in '*?[')
                  and all(s not in ('','.','..') and '**' not in s for s in parts),'CONFIG_INVALID')
            if 'members' in rule:
                check(isinstance(rule['members'],list) and rule['members']
                      and all(s and '/' not in s for s in rule['members']),'CONFIG_INVALID')


def allowed(name, kind):
    n = name.casefold()
    if re.search(r'(^|[._-])(config|settings|secret[s]?|credentials?|tokens?|private|current|live|active|latest|running|passwords?)([._-]|$)',n):
        return False
    if kind == 'sqlite-exact':
        return n.endswith(('.sqlite','.db','.sqlite3'))
    return bool(re.fullmatch(r'part[0-9]+|.+\.(tar\.[a-z]{2,4}|zip|tar|gz|tgz|zst|xz|bz2|bin|u32|parquet|arrow|jsonl|npy|npz|safetensors|pt|ckpt|log)',n))


PROTECTED = re.compile(
    r'(^|[._ /-])(current|active|live|latest|running|pending|inprogress|working|'
    r'candidates|state|src|source|scripts?|code|configs?|settings|secrets?|'
    r'credentials?|tokens?|passwords?|private|keys?|auth|env|restore|registry|'
    r'index|recovery-map|readme|production|deliverables?|release|published|'
    r'当前|运行中|凭证|配置|源码)([._ /-]|$)')


def tracked(root, paths):
    # Never run project scripts or accept caller-provided Git configuration.
    for parent in paths[0].parents:
        if not parent.is_relative_to(root):
            break
        if os.path.lexists(parent/'.git'):
            try:
                result = subprocess.run(
                    ['git','--no-optional-locks','--literal-pathspecs','-c','core.fsmonitor=false',
                     '-C',str(parent),'ls-files','-z','--',*[str(p.relative_to(parent)) for p in paths]],
                    env={'PATH':os.defpath,'GIT_CONFIG_GLOBAL':os.devnull,'GIT_CONFIG_NOSYSTEM':'1'},
                    stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=10)
            except (OSError,subprocess.TimeoutExpired):
                return True
            if result.returncode or result.stdout:
                return True
    return False


def project_guard(root,src,payload,rule):
    kind = payload.get('type','file')
    if kind not in ('file','selection','sqlite-exact') or root == src:
        return 'PROTECTED_ARTIFACT'
    paths = [src/n for n in payload['files']] if kind=='selection' else [src]
    native = kind=='file' and src.suffix.casefold() in ('.tmp','.cache','.pyc')
    for p in paths:
        explicit = (rule and kind=='selection' and p.name in ('SHA256SUMS','manifest.json')
                    and p.name in rule['members'])
        if not p.is_file() or not (native or explicit or allowed(p.name,kind)):
            return 'PROTECTED_ARTIFACT'
        for part in p.relative_to(root).parts:
            n = part.casefold()
            if (PROTECTED.search(n) or (n.startswith('.') and n not in ('.local','.docker-recovery'))
                    or re.search(r'\.(py|sh|js|ts|rs|go|pem|key|yaml|yml|toml|ini|env|sql|json|xml)\.',n)):
                return 'PROTECTED_ARTIFACT'
    for directory in paths[0].parents:
        if not directory.is_relative_to(root):
            break
        if any(os.path.lexists(directory/n) for n in ('RUNNING','.running','running','.active','ACTIVE')):
            return 'ACTIVE_ARTIFACT'
    if tracked(root,paths):
        return 'TRACKED_OR_UNKNOWN'
    if native:
        return 'NATIVE_CLEANUP_ONLY'
    return None


def decide(engine,src,payload):
    """Return matching grant and blocker, or no grant. Never authorize a tree."""
    grants = []
    for policy in engine.scope.get('policies',[]):
        root = Path(policy['project'])
        if not src.is_relative_to(root) or not any(root != r and root.is_relative_to(r) for r in engine.routes):
            continue
        parts = src.relative_to(root).parts
        before = len(grants)
        for rule in policy['rules']:
            pattern = rule['path'].split('/')
            if len(parts)!=len(pattern) or not all(fnmatchcase(x,y) for x,y in zip(parts,pattern)):
                continue
            if rule['type'] != payload.get('type','file'):
                continue
            grants.append((policy,rule,parts))
        if policy.get('project_history') and len(grants)==before:
            grants.append((policy,None,parts))
    if not grants:
        return None, None
    if len(grants)!=1:
        return None,'AMBIGUOUS_OWNER'
    policy,rule,parts = grants[0]
    if not hmac.compare_digest(principal() or '',policy['owner_sha256']):
        return None,'OWNER_MISMATCH'
    if any(overlaps(src,Path(k)) for k in engine.scope['entries']):
        return None,'RELEASE_SCOPE_DENIED'
    if policy.get('project_history'):
        blocker = project_guard(Path(policy['project']),src,payload,rule)
        if blocker:
            return None,blocker
    if rule is None:
        return policy,None
    if any(re.search(r'(^|[._-])(current|live|active|latest|running|secrets?|configs?|credentials?|src|scripts|candidates|state)([._-]|$)',s.casefold()) for s in parts):
        return None,'PROTECTED_ARTIFACT'
    if rule['type']=='selection':
        for name in payload['files']:
            if not any(fnmatchcase(name,m) for m in rule['members']):
                return None,'RELEASE_SCOPE_DENIED'
            if not allowed(name,'file') and not (name in ('SHA256SUMS','manifest.json') and name in rule['members']):
                return None,'PROTECTED_ARTIFACT'
    elif not src.is_file() or not allowed(src.name,rule['type']):
        return None,'PROTECTED_ARTIFACT'
    return policy,None
