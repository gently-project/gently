"""Which sessions' images say how they were taken, and which do not.

Reads every brightfield and volume sidecar under a storage root (read-only)
and reports, per session, the required fields (gently/core/image_metadata.py)
that are missing and from how many images.

    uv run --no-sync python tools/audit_image_metadata.py [root] [--project ID] [--since YYYYMMDD]
"""

import argparse
import os
from collections import Counter
from pathlib import Path

import yaml

from gently.core.image_metadata import missing

_Loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _load(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.load(f, Loader=_Loader) or {}  # noqa: S506 - a safe loader either way
    except (OSError, yaml.YAMLError):
        return {}


def audit_session(sd: Path) -> dict[str, tuple[int, Counter]]:
    """kind -> (images, missing field -> how many images lack it)."""
    found = {
        "bf": list((sd / "snapshots").glob("bf_*.meta.yaml")),
        "volume": list((sd / "embryos").glob("*/volumes/**/t*.meta.yaml")),
    }
    out = {}
    for kind, paths in found.items():
        lacks: Counter = Counter()
        for p in paths:
            lacks.update(missing(kind, _load(p)))
        if paths:
            out[kind] = (len(paths), lacks)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("root", nargs="?", default=os.environ.get("GENTLY_STORAGE_PATH", "D:/Gently3"))
    ap.add_argument("--project", help="only sessions linked to this project id")
    ap.add_argument("--since", default="", help="only session folders from this date on")
    args = ap.parse_args()
    complete = incomplete = 0
    for sd in sorted((Path(args.root) / "sessions").iterdir()):
        if not sd.is_dir() or sd.name < args.since:
            continue
        if args.project and args.project not in str(_load(sd / "session.yaml").get("projects")):
            continue
        for kind, (n, lacks) in audit_session(sd).items():
            if lacks:
                incomplete += 1
                said = ", ".join(f"{k} ({c})" for k, c in sorted(lacks.items()))
                print(f"{sd.name}  {kind:6} {n:5} images  MISSING {said}")
            else:
                complete += 1
                print(f"{sd.name}  {kind:6} {n:5} images  complete")
    print(f"\n{complete} complete, {incomplete} with something missing")


if __name__ == "__main__":
    main()
