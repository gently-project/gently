"""What each feature still has to show on the real instrument, and what it showed.

Features are built against the simulated rig and the tests, and reach the
microscope later. So each one says, in ``rig_checks/<slug>.yaml`` beside the
code, the one or few things only the instrument can show. That is the
definition, and it travels with the build.

A result is true for one rig and one build, so it is kept on the rig:
``<storage>/config/rig_checks.jsonl``, one line per result, appended and never
rewritten. A check's state is its latest result. A pass recorded against a
check whose text has since changed reads as ``recheck``.

``record`` is the one door: the Settings page, the agent's tool and
``just rig-checks`` all go through it. It writes one line to that file and
touches nothing else. It has no way to reach a device or a run.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

DEFINITIONS = Path(__file__).resolve().parents[2] / "rig_checks"
FILENAME = "rig_checks.jsonl"
OUTCOMES = ("passed", "failed", "skipped")
MAX_CHECKS = 4  # the essence, never a test plan

_SLUG = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_FEATURE_KEYS = {"feature", "pr", "essence", "needs", "checks", "awaits_pr"}
_NEEDS_KEYS = ("rig", "time", "risk")
_CHECK_KEYS = {"id", "do", "ask", "expect", "where"}
_CHECK_REQUIRED = ("id", "do", "expect", "where")
_lock = threading.Lock()


class RigCheckRefused(ValueError):
    """A result that cannot be recorded, with the reason."""


def _text(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def problems(doc: Any, slug: str) -> list[str]:
    """What is wrong with one definition, as sentences. Empty when it is sound."""
    out: list[str] = []
    if not _SLUG.match(slug):
        out.append(f"file name {slug!r} is not lower-case words joined by hyphens")
    if not isinstance(doc, dict):
        return [*out, "the file is not a mapping"]
    out += [f"unknown key {k!r}" for k in sorted(set(doc) - _FEATURE_KEYS)]
    for k in ("feature", "essence"):
        if not _text(doc.get(k)):
            out.append(f"{k} is missing or empty")
    pr = doc.get("pr")
    if not (isinstance(pr, list) and pr and all(type(n) is int for n in pr)):
        out.append("pr is not a list of pull request numbers")
    if "awaits_pr" in doc and type(doc["awaits_pr"]) is not int:
        out.append("awaits_pr is not a pull request number")
    needs = doc.get("needs")
    if not isinstance(needs, dict) or set(needs) != set(_NEEDS_KEYS):
        out.append(f"needs does not have exactly {', '.join(_NEEDS_KEYS)}")
    else:
        out += [f"needs.{k} is empty" for k in _NEEDS_KEYS if not _text(needs[k])]
    checks = doc.get("checks")
    if not isinstance(checks, list) or not 1 <= len(checks) <= MAX_CHECKS:
        return [*out, f"checks is not a list of 1 to {MAX_CHECKS}"]
    seen: set[str] = set()
    for i, c in enumerate(checks):
        if not isinstance(c, dict):
            out.append(f"check {i + 1} is not a mapping")
            continue
        cid = c.get("id")
        name = cid if isinstance(cid, str) else f"check {i + 1}"
        if not (isinstance(cid, str) and _SLUG.match(cid)):
            out.append(f"{name}: id is not lower-case words joined by hyphens")
        elif cid in seen:
            out.append(f"{name}: id is used twice")
        else:
            seen.add(cid)
        out += [f"{name}: unknown key {k!r}" for k in sorted(set(c) - _CHECK_KEYS)]
        out += [f"{name}: {k} is missing or empty" for k in _CHECK_REQUIRED if not _text(c.get(k))]
        if "ask" in c and not _text(c["ask"]):
            out.append(f"{name}: ask is empty")
    return out


def _hash(check: dict[str, Any]) -> str:
    """The check's text, so a pass can be told from a pass of an earlier wording."""
    text = json.dumps({k: check.get(k) for k in ("do", "ask", "expect", "where")}, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def definitions(directory: Path | str | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """Every sound definition, and what is wrong with the others.

    A malformed file is left out and named, never raised: the app still
    starts. ``tests/test_rig_checks.py`` is what fails on one.
    """
    features: list[dict[str, Any]] = []
    wrong: list[str] = []
    for f in sorted(Path(directory or DEFINITIONS).glob("*.yaml")):
        try:
            doc = yaml.safe_load(f.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as e:
            wrong.append(f"{f.name}: unreadable: {e}")
            continue
        bad = problems(doc, f.stem)
        if bad:
            wrong += [f"{f.name}: {b}" for b in bad]
            continue
        checks = [
            {
                **{k: str(c[k]).strip() for k in _CHECK_KEYS if k in c},
                "id": f"{f.stem}/{c['id']}",
                "text": _hash(c),
            }
            for c in doc["checks"]
        ]
        features.append(
            {
                "slug": f.stem,
                "feature": doc["feature"].strip(),
                "pr": doc["pr"],
                "awaits_pr": doc.get("awaits_pr"),
                "essence": doc["essence"].strip(),
                "needs": {k: doc["needs"][k].strip() for k in _NEEDS_KEYS},
                "checks": checks,
            }
        )
    for w in wrong:
        logger.warning("rig check definition left out: %s", w)
    return features, wrong


def path(root: Path | str | None = None) -> Path:
    """The results file, beside the settings history under the storage root."""
    from gently.core import settings_history

    return settings_history.path(root).parent / FILENAME


def results(root: Path | str | None = None) -> list[dict[str, Any]]:
    """Every result kept on this rig, oldest first. A line cut short is passed over."""
    p = path(root)
    out: list[dict[str, Any]] = []
    if not p.exists():
        return out
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("check"):
            out.append(row)
    return out


def status(
    root: Path | str | None = None, directory: Path | str | None = None
) -> list[dict[str, Any]]:
    """Every feature with each check's state, features with something still to
    check first, and those whose pull request is not merged after them.

    A state is ``pending`` (never recorded), ``passed``, ``failed``,
    ``skipped``, or ``recheck`` (passed, and the check was reworded since).
    Only ``passed`` is done.
    """
    last: dict[str, dict[str, Any]] = {}
    for row in results(root):
        last[row["check"]] = row
    features, _ = definitions(directory)
    for f in features:
        for c in f["checks"]:
            r = last.get(c["id"])
            c["last"] = r
            if r is None:
                c["state"] = "pending"
            elif r.get("outcome") == "passed" and r.get("text") != c["text"]:
                c["state"] = "recheck"
            else:
                c["state"] = r.get("outcome")
        f["checks"].sort(key=lambda c: c["state"] == "passed")
        f["open"] = sum(c["state"] != "passed" for c in f["checks"])
    features.sort(key=lambda f: (f["open"] == 0, f["awaits_pr"] is not None))
    return features


def record(
    check_id: str,
    outcome: str,
    note: str = "",
    *,
    by: str,
    root: Path | str | None = None,
    directory: Path | str | None = None,
) -> dict[str, Any]:
    """Append one result and return the line written.

    ``by`` is the operator's name, or ``agent``. A failed or skipped check
    says what was seen or why, so the line is worth reading later.
    """
    from gently._version import build_commit, build_id

    check = next(
        (c for f in definitions(directory)[0] for c in f["checks"] if c["id"] == check_id), None
    )
    if check is None:
        raise RigCheckRefused(f"no rig check {check_id!r}")
    if outcome not in OUTCOMES:
        raise RigCheckRefused(f"outcome is one of {', '.join(OUTCOMES)}, not {outcome!r}")
    note = (note or "").strip()
    if outcome != "passed" and not note:
        raise RigCheckRefused(f"a {outcome} check needs a note: what was seen, or why not run")
    by = (by or "").strip()
    if not by:
        raise RigCheckRefused("a result says who recorded it")
    row = {
        "at": datetime.now(timezone.utc).isoformat(),
        "check": check_id,
        "outcome": outcome,
        "note": note,
        "by": by,
        "build": build_id(),
        "commit": build_commit(),
        "text": check["text"],
    }
    target = path(root)
    with _lock:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    return row


def _main(argv: list[str] | None = None) -> int:
    import argparse
    import getpass

    from gently._version import build_id

    ap = argparse.ArgumentParser(
        prog="just rig-checks",
        description="What this build still has to show on the instrument, and recording it.",
    )
    ap.add_argument("--storage", help="the storage root to read and write (the rig's, at the rig)")
    ap.add_argument("--by", default=getpass.getuser(), help="who ran it (default: your login)")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("list", help="every check, the unverified ones in full (the default)")
    rec = sub.add_parser("record", help="record what a check showed")
    rec.add_argument("check_id")
    rec.add_argument("outcome", choices=OUTCOMES)
    # The rest of the line, unquoted: `just` passes its arguments on as words.
    rec.add_argument("note", nargs="*", help="what was seen")
    args = ap.parse_args(argv)

    if args.cmd == "record":
        try:
            row = record(
                args.check_id, args.outcome, " ".join(args.note), by=args.by, root=args.storage
            )
        except RigCheckRefused as e:
            print(f"Not recorded: {e}")
            return 2
        print(f"{row['check']}: {row['outcome']} on {row['build']} by {row['by']}")
        return 0

    features = status(args.storage)
    todo = sum(f["open"] for f in features)
    print(f"Build {build_id()} · results in {path(args.storage)}")
    print(f"{todo} of {sum(len(f['checks']) for f in features)} checks not yet passed here\n")
    for f in features:
        prs = ", ".join(f"#{n}" for n in f["pr"])
        waits = f"  [not in this build until #{f['awaits_pr']} merges]" if f["awaits_pr"] else ""
        print(f"{f['feature']} ({prs}){waits}")
        if f["open"]:
            print(f"  essence: {f['essence']}")
            print(
                "  needs: {rig} · {time} · risk: {risk}".format(**f["needs"]),
            )
        for c in f["checks"]:
            r = c["last"]
            was = f"  ({r['build']}, {r['by']}: {r['note'] or 'no note'})" if r else ""
            print(f"  [{c['state']}] {c['id']}{was}")
            if c["state"] != "passed":
                for k in ("do", "ask", "expect", "where"):
                    if c.get(k):
                        print(f"      {k}: " + c[k].replace("\n", "\n          "))
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
