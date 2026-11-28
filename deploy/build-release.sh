#!/usr/bin/env bash
set -euo pipefail
umask 022
cd "$(git rev-parse --show-toplevel)"
sha=$(git rev-parse HEAD)
if [[ -n $(git status --porcelain --untracked-files=normal) ]]; then
  echo "Build a committed revision in a clean checkout" >&2
  exit 1
fi
source_dir=$(mktemp -d)
trap 'rm -rf -- "$source_dir"' EXIT
dest="$PWD/dist"
mkdir -p "$dest" "$source_dir/src" "$source_dir/package/wheels"
git archive "$sha" | tar -xf - -C "$source_dir/src"
cd "$source_dir/src"
pkg="$source_dir/package"
python3.12 -c 'import sys; assert sys.platform == "linux"'
uv export --locked --no-dev --no-emit-project --output-file "$pkg/requirements.txt" >/dev/null
uv venv --seed --python python3.12 "$source_dir/download-tools"
"$source_dir/download-tools/bin/python" -m pip download --require-hashes --only-binary=:all: -q \
  -r "$pkg/requirements.txt" -d "$pkg/wheels"
uv build --wheel --out-dir "$pkg" --python python3.12
cp -r alembic alembic.ini config contracts "$pkg/"
cp deploy/nexus.service deploy/platform.env.example "$pkg/"
cp scripts/check_data_services.py deploy/probe_release.py "$pkg/"
printf '%s\n' "$sha" > "$pkg/commit"
sha256sum uv.lock > "$pkg/lock.sha256"
cp uv.lock "$pkg/"
uv run --locked --no-dev alembic heads | awk '{print $1}' > "$pkg/schema-head"
[[ $(wc -l < "$pkg/schema-head") == 1 ]]
{
  uname -sm
  python3.12 --version
  uv --version
  printf 'build=%s\n' "${BUILD_NUMBER:-local}"
} > "$pkg/build-info"
cd "$pkg"
find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS
artifact="$dest/nexus-$sha.tar.gz"
tar -czf "$source_dir/artifact" .
# Hard-link publication prevents accidental replacement of a previously built version.
temp_archive=$(mktemp "$dest/.archive.XXXXXXXX")
cp "$source_dir/artifact" "$temp_archive"
if ! ln "$temp_archive" "$artifact"; then rm -f "$temp_archive"; exit 1; fi
rm "$temp_archive"
sha256sum "$artifact"
