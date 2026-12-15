#!/usr/bin/env bash
#
# scripts/release.sh — cut a release from ``dev``: bump, tag, move master.
#
#   scripts/release.sh <X.Y.Z | patch | minor | major>
#
# Usually run through make: ``make release V=1.2.3``, ``make release-patch``,
# ``make release-minor`` or ``make release-major``.
#
# Steps, each refusing to go on when something is off:
#   1. dev is checked out, clean, equal to origin/dev, and master can
#      fast-forward to it; the tag does not exist yet; CHANGELOG has an
#      ``## [Unreleased]`` section with something in it.
#   2. ``make ci-check`` (skip with SKIP_CHECKS=1 when CI is already green
#      on this commit).
#   3. Bump ``version`` in pyproject.toml, close ``## [Unreleased]`` in
#      CHANGELOG.md as ``## [X.Y.Z] — <today>``, commit
#      ``chore(release): vX.Y.Z`` and tag ``vX.Y.Z``.
#   4. Push dev, fast-forward master to it, push the tag. The Release
#      workflow then publishes the GitHub release from the CHANGELOG
#      section.
#
# Nothing is deployed: production still goes through Actions -> Deploy
# (or ``make deploy`` on the VM). The desktop app has its own
# ``desktop-vX.Y.Z`` tags and version; this script does not touch them.
# Set YES=1 to skip the confirmation prompt.

set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

die() {
    echo "release: $*" >&2
    exit 1
}

arg="${1:-}"
[ -n "$arg" ] || die "usage: scripts/release.sh <X.Y.Z|patch|minor|major>"

current="$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"
IFS='.' read -r major minor patch <<<"$current"

case "$arg" in
    patch) next="${major}.${minor}.$((patch + 1))" ;;
    minor) next="${major}.$((minor + 1)).0" ;;
    major) next="$((major + 1)).0.0" ;;
    *) next="${arg#v}" ;;
esac
[[ "$next" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "not a version: $next"
tag="v$next"

branch="$(git rev-parse --abbrev-ref HEAD)"
[ "$branch" = "dev" ] || die "check out dev first (on $branch)"
[ -z "$(git status --porcelain)" ] || die "working tree is not clean"

git fetch --tags --force origin dev master
[ "$(git rev-parse HEAD)" = "$(git rev-parse origin/dev)" ] || die "dev differs from origin/dev: pull or push first"
git merge-base --is-ancestor origin/master HEAD || die "master has commits dev lacks: rebase dev onto master first"
if git rev-parse -q --verify "refs/tags/$tag" >/dev/null; then
    die "tag $tag already exists"
fi

python3 - <<'PY' || die "CHANGELOG.md has no ## [Unreleased] entries"
import re
text = open("CHANGELOG.md", encoding="utf-8").read()
match = re.search(r"^## \[Unreleased\]\n(.*?)(?=^## \[)", text, re.S | re.M)
raise SystemExit(0 if match and match.group(1).strip() else 1)
PY

echo "Release $current -> $next from dev $(git rev-parse --short HEAD); master moves to it."
if [ -z "${YES:-}" ]; then
    read -r -p "Go on? [y/N] " answer
    [ "$answer" = "y" ] || [ "$answer" = "Y" ] || die "stopped"
fi

if [ -z "${SKIP_CHECKS:-}" ]; then
    echo "==> make ci-check"
    make ci-check
else
    echo "==> SKIP_CHECKS set: relying on CI for $(git rev-parse --short HEAD)"
fi

echo "==> Bumping pyproject.toml and CHANGELOG.md to $next"
python3 - "$next" <<'PY'
import datetime
import re
import sys

version = sys.argv[1]
today = datetime.date.today().isoformat()

with open("pyproject.toml", encoding="utf-8") as f:
    text = f.read()
text, count = re.subn(r'^version = "[^"]+"', f'version = "{version}"', text, count=1, flags=re.M)
if count != 1:
    raise SystemExit("pyproject.toml: no version line")
with open("pyproject.toml", "w", encoding="utf-8") as f:
    f.write(text)

with open("CHANGELOG.md", encoding="utf-8") as f:
    text = f.read()
text = text.replace("## [Unreleased]\n", f"## [Unreleased]\n\n## [{version}] — {today}\n", 1)
with open("CHANGELOG.md", "w", encoding="utf-8") as f:
    f.write(text)
PY

git add pyproject.toml CHANGELOG.md
git commit -m "chore(release): $tag"
git tag -a "$tag" -m "Acta $tag"

echo "==> Pushing dev, master and $tag"
git push origin dev
git push origin dev:master
git push origin "$tag"

echo ""
echo "Released $tag. The Release workflow publishes the GitHub release."
echo "Deploy when ready: Actions -> Deploy -> master (or make deploy on the VM)."
