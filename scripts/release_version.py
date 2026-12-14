"""Check a release tag against the SDK's version, for .github/workflows/release.yml.

    python scripts/release_version.py v0.1.0-rc.1 packages/sdk/pyproject.toml

A tag is vX.Y.Z (a release) or vX.Y.Z-rc.N (a release candidate). X.Y.Z must equal the version
in pyproject.toml. For a release candidate the PEP 440 form (X.Y.Zrc.N -> X.Y.ZrcN) is written
into pyproject.toml, so the package built next is that candidate. Prints GitHub output lines:
version (PEP 440), image_tag (the tag without its v) and rc (true or false).
"""

import re
import sys
from pathlib import Path

TAG = re.compile(r"v(\d+\.\d+\.\d+)(?:-rc\.(\d+))?")
VERSION_LINE = re.compile(r'^version = "([^"]+)"$', re.MULTILINE)


def tag_version(tag: str) -> tuple[str, bool]:
    """The PEP 440 version a tag stands for, and whether it is a release candidate."""
    match = TAG.fullmatch(tag)
    if match is None:
        raise ValueError(f"{tag!r} is not a release tag (vX.Y.Z or vX.Y.Z-rc.N)")
    base, rc = match.groups()
    return (f"{base}rc{rc}", True) if rc else (base, False)


def check(pyproject: Path, tag: str) -> str:
    """Check the tag against pyproject's version; write the rc version in. Returns the version."""
    version, rc = tag_version(tag)
    text = pyproject.read_text(encoding="utf-8")
    found = VERSION_LINE.search(text)
    if found is None:
        raise ValueError(f"no version line in {pyproject}")
    base = version.split("rc")[0]
    if found.group(1) != base:
        raise ValueError(f"tag {tag} is version {base}, but {pyproject} says {found.group(1)}")
    if rc:
        pyproject.write_text(VERSION_LINE.sub(f'version = "{version}"', text, count=1), "utf-8")
    return version


def main() -> int:
    tag, pyproject = sys.argv[1], Path(sys.argv[2])
    try:
        version = check(pyproject, tag)
    except ValueError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    print(f"version={version}")
    print(f"image_tag={tag.removeprefix('v')}")
    print(f"rc={'true' if tag_version(tag)[1] else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
