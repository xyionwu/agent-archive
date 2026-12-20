"""Read-only OSS acceptance from an existing synthetic smoke prefix."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def run():
    executable,envfile,bucket,prefix,aid=sys.argv[1:]
    env = os.environ.copy()
    for line in Path(envfile).read_text().splitlines():
        name,sep,value = line.strip().removeprefix('export ').partition('=')
        if sep and name in {'OSS_ACCESS_KEY_ID','OSS_ACCESS_KEY_SECRET','OSS_ENDPOINT'}:
            env[name]=value.strip().strip("'\"")
    with tempfile.TemporaryDirectory() as t:
        base=Path(t).resolve()
        work=base/'work'
        work.mkdir()
        spec=dict(type='oss',bucket=bucket,prefix=prefix)
        route=dict(root=str(work),backend='smoke',allow_archive=True,allow_evict=False,
                   required_verified_copies=1,verification='full_readback_sha256')
        config=base/'config/agent-archive/config.yaml'
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps(dict(version=1,routes=[route],backends={'smoke':spec})))
        env.update(XDG_DATA_HOME=str(base/'data'),XDG_CONFIG_HOME=str(base/'config'))
        for args in (('reindex','--backend','smoke'),('restore',aid,'--to',work/'copy')):
            p=subprocess.run([executable,*args,'--json'],capture_output=True,cwd=base,env=env)
            result=json.loads(p.stdout)
            print(result['state'],result.get('error_code'),result['download_bytes'],flush=True)
            if p.returncode:
                sys.exit(1)
        assert (work/'copy/data').read_bytes()==b'abc'
        assert (work/'copy/empty').is_dir()
        assert (work/'copy/large').stat().st_size==2**20+17
        assert (work/'copy/.hidden').stat().st_size==0


if __name__=='__main__':
    run()
