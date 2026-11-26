#!/usr/bin/env python3
"""Restore the pinned dataset for code-only checkouts; never overwrite task edits."""
import argparse
import json
from pathlib import Path
import re
import shutil
import tempfile

from build_dataset import canonical_hash, inventory, verify
from install_dataset import install


def check_tasks(root: Path, requirement: dict):
    tasks=sorted(p for p in root.iterdir() if p.is_dir())
    entries={p.name:inventory(p) for p in tasks}
    if len(tasks)!=requirement['task_count'] or canonical_hash(entries)!=requirement['source_content_sha256']:
        raise ValueError('installed tasks differ from dataset pin; refusing to overwrite them')


def ensure(repo:Path,release:Path|None=None,download=False):
    repo=repo.resolve()
    pin=repo/'dataset-requirement.json'
    tasks=repo/'tasks'
    if not pin.is_file():
        if any(tasks.glob('*/task.toml')):
            return {'status':'DEVELOPMENT_TREE','downloaded':False}
        raise ValueError('no tasks or dataset requirement; full task checks cannot run')
    requirement=json.loads(pin.read_text())
    if not re.fullmatch(r'[a-f0-9]{64}',str(requirement.get('source_content_sha256',''))):
        raise ValueError('missing dataset content fingerprint')
    if type(requirement.get('task_count')) is not int or requirement['task_count']<=0:
        raise ValueError('invalid dataset task count')
    if tasks.exists() or tasks.is_symlink():
        if tasks.is_symlink():
            raise ValueError('task root must not be a symlink')
        check_tasks(tasks,requirement)
        return {'status':'VERIFIED_EXISTING','downloaded':False}

    def install_release(source):
        info=verify(source)
        record=json.loads((source/'release.json').read_text())
        if (info['version']!=requirement['dataset_version'] or
                info['task_count']!=requirement['task_count'] or
                record['source_content_sha256']!=requirement['source_content_sha256']):
            raise ValueError('release does not match code dataset pin')
        install(source,tasks)
        check_tasks(tasks,requirement)

    if release is not None:
        install_release(release.resolve())
        return {'status':'INSTALLED_LOCAL','downloaded':False}
    name,revision=requirement.get('hf_repository'),requirement.get('hf_revision')
    if not (isinstance(name,str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*',name)
            and isinstance(revision,str) and re.fullmatch(r'[a-f0-9]{40}',revision)):
        raise ValueError('HF repository and immutable 40-character commit are not configured; use --release locally')
    if not download:
        raise ValueError('dataset absent; use --download or --release')
    from huggingface_hub import snapshot_download
    snapshot=Path(snapshot_download(repo_id=name,repo_type='dataset',revision=revision))
    # HF cache entries can be symlinks. Materialize an isolated copy before strict verification.
    with tempfile.TemporaryDirectory(prefix='wsb-dataset-') as temp:
        source=Path(temp)/'release'
        shutil.copytree(snapshot,source,symlinks=False)
        install_release(source)
    return {'status':'INSTALLED_HF','downloaded':True,'revision':revision}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo',type=Path,default=Path('.'))
    parser.add_argument('--release',type=Path)
    parser.add_argument('--download',action='store_true')
    args=parser.parse_args()
    try:
        print(json.dumps(ensure(args.repo,args.release,args.download)))
    except (ValueError,OSError,KeyError,TypeError) as error:
        raise SystemExit(str(error))


if __name__=='__main__':
    main()
