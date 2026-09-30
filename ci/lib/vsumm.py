#!/usr/bin/env python3
"""One-line JSON summary of a verifier output directory (/logs/verifier of a trial or direct run): file list
(with type: f=file, d=dir, l=symlink) and the first bytes of the reward files and of any small JSON/TXT
status files the judge wrote.

Usage: vsumm.py <verifier_dir> [--max-files 40] [--peek name ...]
Default peek list: reward.json reward.txt apparatus-error.txt timeout.json canary.json trusted-control.json
"""
import json
import os
import sys

PEEK = ["reward.json", "reward.txt", "apparatus-error.txt", "timeout.json", "canary.json", "trusted-control.json"]


def main():
    v = sys.argv[1]
    args = sys.argv[2:]
    peek = list(PEEK)
    if "--peek" in args:
        peek = args[args.index("--peek") + 1:]
    limit = int(args[args.index("--max-files") + 1]) if "--max-files" in args else 40
    o = {}
    if not os.path.isdir(v):
        o["files"] = None
    else:
        ents = []
        for n in sorted(os.listdir(v))[:limit]:
            p = os.path.join(v, n)
            ents.append(n + ":" + ("l" if os.path.islink(p) else "d" if os.path.isdir(p) else "f"))
        o["files"] = ents
        for n in peek:
            p = os.path.join(v, n)
            if os.path.isfile(p) and not os.path.islink(p):
                try:
                    o[n] = open(p, errors="replace").read(200).strip()
                except OSError as e:
                    o[n] = "unreadable:" + type(e).__name__
    print(json.dumps(o, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
