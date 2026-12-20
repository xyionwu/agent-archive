"""Project restrictions are additive. Never execute project code or follow a remote URI."""
import json
import os
from pathlib import Path
import re
import stat
import unicodedata

import yaml

from .fs import Failure, check, path, read_file

MARKER = '.agent-archive.yaml'
KINDS = {'datasets': 'dataset_root_dir', 'checkpoints': 'checkpoint_root_dir',
         'tests': 'test_root_dir'}


def folded(p):
    return Path(unicodedata.normalize('NFD', str(p).casefold()))


def overlaps(a, b):
    a, b = folded(a), folded(b)
    return a.is_relative_to(b) or b.is_relative_to(a)


def read(p):
    check(p.resolve() == p and stat.S_ISREG(p.lstat().st_mode), 'PROJECT_POLICY_INVALID')
    with read_file(p) as f:
        raw = f.read(1024 * 1024 + 1)
    check(len(raw) <= 1024 * 1024, 'PROJECT_POLICY_INVALID')
    return raw.decode('utf-8')


def unique(pairs):
    out = dict(pairs)
    check(len(out) == len(pairs), 'PROJECT_POLICY_INVALID')
    return out


def document(p):
    value = json.loads(read(p), object_pairs_hook=unique)
    check(isinstance(value, dict) and value['schema_version'] == 1, 'PROJECT_POLICY_INVALID')
    return value


def relative(value):
    check(isinstance(value, str) and value and not value.startswith(('/', '~'))
          and not any(c in value for c in '*?[]\\\0')
          and all(part not in ('', '.', '..') for part in value.split('/')),
          'PROJECT_POLICY_INVALID')
    return Path(value)


def reject(result, owner, reason, resource=None):
    result.update(project_policy={'managed_by': owner, 'decision': 'project', 'reason': reason},
                  next_action='use project resource management')
    if resource:
        result['project_policy']['resource'] = resource
    raise Failure('PROJECT_MANAGED')


def restrict(root, target, policy, result):
    check(isinstance(policy, dict) and set(policy) <= {'mode', 'managed_by', 'exclude'}
          and policy['mode'] in ('fallback', 'managed'), 'PROJECT_POLICY_INVALID')
    owner = policy.get('managed_by', 'project')
    check(isinstance(owner, str) and re.fullmatch(r'[\w.-]{1,100}', owner),
          'PROJECT_POLICY_INVALID')
    exclusions = policy.get('exclude', [])
    check(isinstance(exclusions, list), 'PROJECT_POLICY_INVALID')
    if policy['mode'] == 'managed' or folded(target) == folded(root):
        reject(result, owner, 'project_root')
    for pattern in exclusions:
        directory = root / relative(pattern.removesuffix('/**'))
        if overlaps(target, directory):
            reject(result, owner, 'excluded')
    result['project_policy'] = dict(managed_by=owner, decision='fallback')


def experiment(root, target, result):
    """Use the real data roots, exact registry IDs, aliases and registered links."""
    owner = 'experiment-helper'
    config = root/'configs'
    inside = overlaps(root, target)
    try:
        paths = document(config/'paths.json')
        roots = {}
        for kind, key in KINDS.items():
            value = Path(paths[key])
            check(value.is_absolute() and '..' not in value.parts, 'PROJECT_POLICY_INVALID')
            roots[kind] = Path(os.path.normpath(value))
    except Exception:
        if inside:
            raise
        # An unavailable external project must not disable independent workspaces.
        return
    matches = [kind for kind, directory in roots.items() if overlaps(directory, target)]
    if not inside and not matches:
        return
    if inside:
        for name in ('configs', 'analysis', 'knowledge', 'tools', *KINDS):
            if overlaps(target, root/name):
                reject(result, owner, 'project_directory')
    count = 0
    for kind, data_root in roots.items():
        groups = config/kind
        check(groups.resolve() == groups and groups.is_dir(), 'PROJECT_POLICY_INVALID')
        for group in groups.iterdir():
            if group.name.startswith('.'):
                continue
            check(not group.is_symlink(), 'PROJECT_POLICY_INVALID')
            if not group.is_dir():
                continue
            entry = document(group/'resource.json')
            rid = kind + '/' + group.name
            check(entry['id'] == rid and isinstance(entry.get('aliases', []), list),
                  'PROJECT_POLICY_INVALID')
            count += 1
            for name in [group.name, *entry.get('aliases', [])]:
                check(len(relative(name).parts) == 1, 'PROJECT_POLICY_INVALID')
                for base in (data_root, root/'outputs'/kind):
                    if overlaps(target, base/name):
                        reject(result, owner, 'registered_resource', rid)
            for links in entry.get('links', {}).values():
                check(isinstance(links, list), 'PROJECT_POLICY_INVALID')
                for link in links:
                    if overlaps(target, root/relative(link)):
                        reject(result, owner, 'registered_link', rid)
    if matches:
        reject(result, owner, 'project_data_root')
    result['project_policy'] = dict(managed_by=owner, decision='fallback', registered=count)


class Projects:
    def __init__(self, configured, routes, loader):
        self.loader = loader
        self.routes = routes
        self.roots = []
        check(isinstance(configured, list), 'CONFIG_INVALID')
        for project in configured:
            check(set(project) == {'root', 'registry'} and
                  project['registry'] == 'experiment-helper'
                  and Path(project['root']).expanduser().is_absolute(), 'CONFIG_INVALID')
            root = path(project['root'])
            check(any(root.is_relative_to(r) and root != r for r in routes), 'CONFIG_INVALID')
            self.roots.append(root)

    def check(self, target, result):
        result.pop('project_policy', None)
        try:
            for root in self.roots:
                experiment(root, target, result)
            roots = [r for r in self.routes if target.is_relative_to(r)]
            if not roots:
                return
            outer = min(roots, key=lambda r: len(r.parts))
            directories = [p for p in target.parents if p.is_relative_to(outer)]
            if target.is_dir():
                directories.insert(0, target)
            for directory in reversed(directories):
                marker = directory/MARKER
                try:
                    marker.lstat()
                except FileNotFoundError:
                    continue
                text = read(marker)
                check(len(text) <= 65536, 'PROJECT_POLICY_INVALID')
                check(not any(isinstance(t, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken,
                                             yaml.tokens.TagToken))
                              or getattr(t, 'value', None) == '<<' for t in yaml.scan(text)),
                      'PROJECT_POLICY_INVALID')
                restrict(directory, target, yaml.load(text, Loader=self.loader), result)
        except Exception as exc:
            if isinstance(exc, Failure) and str(exc) == 'PROJECT_MANAGED':
                raise
            result['project_policy'] = {'decision': 'blocked'}
            result['next_action'] = 'check project policy and registry'
            raise Failure('PROJECT_POLICY_INVALID') from None
