#!/usr/bin/env python3
"""Verify a local release and extract task directories into a fresh destination."""
import argparse
from pathlib import Path
import shutil
import tarfile

from build_dataset import verify


def install(source:Path,destination:Path):
    source=source.resolve()
    destination=destination.absolute()
    if destination.exists() or destination.is_symlink() or destination.resolve().is_relative_to(source) or source.is_relative_to(destination.resolve()):
        raise ValueError('use a fresh destination outside the release')
    result=verify(source)  # checks every member, hashes, root, type and permissions
    destination.mkdir(parents=True)
    for path in sorted((source/'archives').glob('*.tar.gz')):
        with tarfile.open(path,'r:gz') as tar:
            directories=[]
            for member in tar:
                target=destination/member.name
                if member.isdir():
                    target.mkdir(parents=True,exist_ok=True)
                    directories.append((target,member.mode))
                else:
                    target.parent.mkdir(parents=True,exist_ok=True)
                    with tar.extractfile(member) as stream, target.open('xb') as out:
                        shutil.copyfileobj(stream,out)
                    target.chmod(member.mode)
            for target,mode in reversed(directories):
                target.chmod(mode)
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('release',type=Path)
    p.add_argument('destination',type=Path)
    args=p.parse_args()
    result=install(args.release,args.destination)
    print(f"Verified and extracted {result['task_count']} tasks from {result['version']}")


if __name__=='__main__':
    main()
