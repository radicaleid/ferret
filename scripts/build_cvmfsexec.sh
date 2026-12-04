#!/bin/bash
# Build a new self-extracting cvmfsexec and install it next to the old ones, without touching them.
#
# When: NOT for new ATLAS releases or nightlies (those come live from the repositories). Rebuild when
# the CVMFS client itself should change: a new CVMFS release with a fix you need (or a security fix),
# a new cvmfsexec release, or a new OS in the image (el9 -> el10: --machine rhel10-x86_64).
#
# What it does, in a temporary folder that is always removed:
#   1. clones cvmfsexec at a release tag (default: the newest), runs `makedist [-v] -m <machine> <source>`
#   2. optionally carries the *.local settings over from the cvmfsexec you use now (--keep-local)
#   3. `makedist -o` -> one self-extracting file; reads its cvmfsexec and CVMFS versions
#   4. installs it under a new name (cvmfsexec_<cvmfsexec version>_<el>) with a .info file beside it:
#      copied in as a hidden temporary file, then renamed (atomic), so a job copying the old file
#      never sees half a file; an existing file of that name is never overwritten
#   5. optionally test-mounts atlas.cern.ch with it (--test-mount)
#   6. prints the user/config.yaml lines to switch to it; nothing switches by itself
#
# Run it where there is internet (through the proxy) and curl, rpm2cpio, cpio, git: your submit host
# or a facility login node. The result runs on the --machine you name, not on the build host.
#
# Usage:
#   build_cvmfsexec.sh --dest DIR [--source osg|egi|default|none] [--machine rhel9-x86_64]
#                      [--cvmfs-version X.Y.Z] [--cvmfsexec-ref TAG] [--cvmfsexec-repo URL|DIR]
#                      [--keep-local OLD_CVMFSEXEC] [--group GROUP] [--name NAME] [--test-mount] [--dry-run]
set -euo pipefail

DEST="" SOURCE=osg MACHINE=rhel9-x86_64 CVMFS_VERSION="" REF="" REPO=https://github.com/cvmfs/cvmfsexec
KEEP_LOCAL="" GROUP="" NAME="" TEST_MOUNT=0 DRY_RUN=0
TEST_REPO=atlas.cern.ch                       # --test-mount: mounted, then its repo/ folder listed

say() { echo "[build_cvmfsexec] $*" >&2; }
die() { say "ERROR: $*"; exit 1; }
usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit "${1:-0}"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --dest) DEST=$2; shift 2 ;;
        --source) SOURCE=$2; shift 2 ;;
        --machine) MACHINE=$2; shift 2 ;;
        --cvmfs-version) CVMFS_VERSION=$2; shift 2 ;;
        --cvmfsexec-ref) REF=$2; shift 2 ;;
        --cvmfsexec-repo) REPO=$2; shift 2 ;;
        --keep-local) KEEP_LOCAL=$2; shift 2 ;;
        --group) GROUP=$2; shift 2 ;;
        --name) NAME=$2; shift 2 ;;
        --test-mount) TEST_MOUNT=1; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) usage 0 ;;
        *) say "unknown option $1"; usage 2 ;;
    esac
done

# ---- checks before anything is made ---------------------------------------------------------------
[ -n "$DEST" ] || die "--dest DIR is required (where the cvmfsexec files live)"
[ -d "$DEST" ] || die "--dest $DEST is not a folder"
[ -w "$DEST" ] || die "--dest $DEST is not writable for you"
case "$SOURCE" in osg|egi|default|none) ;; *) die "--source is osg, egi, default or none (got $SOURCE)" ;; esac
[[ "$MACHINE" =~ ^rhel([0-9]+)-[a-z0-9_]+$ ]] || die "--machine looks like rhel9-x86_64 (got $MACHINE)"
EL="el${BASH_REMATCH[1]}"
[ -z "$KEEP_LOCAL" ] || [ -f "$KEEP_LOCAL" ] || die "--keep-local $KEEP_LOCAL is not a file"
[ -z "$GROUP" ] || id -Gn | tr ' ' '\n' | grep -qx "$GROUP" || die "group $GROUP is not one of yours"
for tool in git curl rpm2cpio cpio tar sha256sum; do
    command -v "$tool" > /dev/null || die "$tool is needed (makedist needs curl, rpm2cpio and cpio)"
done
say "plan: cvmfsexec from $REPO at ${REF:-the newest release}, CVMFS ${CVMFS_VERSION:-latest} from '$SOURCE' for $MACHINE -> $DEST"
[ "$DRY_RUN" = 0 ] || { say "dry run: nothing built"; exit 0; }

WORK=$(mktemp -d "${TMPDIR:-/tmp}/build_cvmfsexec.XXXXXX")
trap 'rm -rf "$WORK"' EXIT                    # nothing is left behind, whatever happens

# ---- 1. cvmfsexec at a release, and the distribution ------------------------------------------------
git clone -q "$REPO" "$WORK/cvmfsexec" || die "cannot clone $REPO"
cd "$WORK/cvmfsexec"
REF=${REF:-$(git tag --sort=-v:refname | grep -E '^v?[0-9]+(\.[0-9]+)+$' | head -n 1)}
[ -n "$REF" ] || die "no release tag in $REPO (give --cvmfsexec-ref)"
git -c advice.detachedHead=false checkout -q "$REF" || die "no such cvmfsexec ref: $REF"
COMMIT=$(git rev-parse --short HEAD)
say "cvmfsexec $REF ($COMMIT): makedist ${CVMFS_VERSION:+-v $CVMFS_VERSION }-m $MACHINE $SOURCE"
./makedist ${CVMFS_VERSION:+-v "$CVMFS_VERSION"} -m "$MACHINE" "$SOURCE" >&2 || die "makedist failed"
[ -f dist/.cvmfsexecdist ] || die "makedist made no dist/"

# ---- 2. the *.local settings of the cvmfsexec you use now (optional) --------------------------------
if [ -n "$KEEP_LOCAL" ]; then
    line=$(awk '/^__TAR_BELOW__/ {print NR + 1; exit}' "$KEEP_LOCAL")
    [ -n "$line" ] || die "$KEEP_LOCAL is not a self-extracting cvmfsexec (no __TAR_BELOW__)"
    mkdir -p "$WORK/old"
    tail -n "+$line" "$KEEP_LOCAL" > "$WORK/old.tar"
    tar -xf "$WORK/old.tar" -C "$WORK/old" || die "cannot unpack $KEEP_LOCAL"
    n=0
    while IFS= read -r f; do
        rel=${f#"$WORK/old/"}
        mkdir -p "$(dirname "$rel")"
        if [ -f "$rel" ] && ! cmp -s "$f" "$rel"; then
            say "carried over $rel (it differs from the new one):"
            diff -u "$rel" "$f" >&2 || true
        else
            say "carried over $rel"
        fi
        cp "$f" "$rel"; n=$((n + 1))
    done < <(find "$WORK/old/dist/etc/cvmfs" -name '*.local' -type f 2>/dev/null)
    say "$n *.local file(s) carried over from $KEEP_LOCAL$([ "$n" -gt 0 ] || echo ' (it had none)')"
fi

# ---- 3. one self-extracting file, and what is in it --------------------------------------------------
mkdir -p "$WORK/out"
./makedist -o "$WORK/out/cvmfsexec" >&2 || die "makedist -o failed"
EXEC_VERSION=$("$WORK/out/cvmfsexec" -v 2>/dev/null | tail -n 1 | tr -d '[:space:]') || true
[ -n "$EXEC_VERSION" ] || die "the new file does not report a version (cvmfsexec -v)"
# the cache plugins in the client package (cvmfs_cache_ram: Ferret's cvmfs.cache.memory)
CACHE_PLUGINS=$(ls dist/usr/libexec/cvmfs/cache 2>/dev/null | tr '\n' ' ') || true
CVMFS_CLIENT=$(LD_LIBRARY_PATH="dist/usr/lib64:dist/usr/lib" dist/usr/bin/cvmfs2 --version 2>/dev/null |
               grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1) || true
NAME=${NAME:-cvmfsexec_${EXEC_VERSION}_${EL}}
TARGET="$DEST/$NAME"
SUM=$(sha256sum "$WORK/out/cvmfsexec" | cut -d' ' -f1)

# ---- 4. install under a new name, never over an existing file ---------------------------------------
if [ -e "$TARGET" ]; then
    if [ "$(sha256sum "$TARGET" | cut -d' ' -f1)" = "$SUM" ]; then
        say "$TARGET is already this build; nothing to do"; exit 0
    fi
    die "$TARGET exists and differs; give --name for a new name (it is never overwritten)"
fi
tmp="$DEST/.$NAME.tmp.$$"
cp "$WORK/out/cvmfsexec" "$tmp"
chmod "$([ -n "$GROUP" ] && echo 0775 || echo 0755)" "$tmp"
[ -z "$GROUP" ] || chgrp "$GROUP" "$tmp"
mv "$tmp" "$TARGET"                           # atomic within one file system
cat > "$TARGET.info" <<INFO
built=$(date -u '+%Y-%m-%d %H:%M:%S UTC') by $(id -un) on $(hostname -s)
cvmfsexec=$EXEC_VERSION ($REF, $COMMIT, $REPO)
cvmfs_client=${CVMFS_CLIENT:-unknown}
cache_plugins=${CACHE_PLUGINS:-none}
source=$SOURCE
machine=$MACHINE
local_settings_from=${KEEP_LOCAL:-none}
sha256=$SUM
INFO
[ -z "$GROUP" ] || chgrp "$GROUP" "$TARGET.info"
say "installed $TARGET (cvmfsexec $EXEC_VERSION, CVMFS ${CVMFS_CLIENT:-unknown}; cache plugins: ${CACHE_PLUGINS:-none})"

# ---- 5. a real mount with it (optional: needs user namespaces, fuse and the network here) -------------
if [ "$TEST_MOUNT" = 1 ]; then
    mkdir -p "$WORK/test" && cp "$TARGET" "$WORK/test/cvmfsexec"
    if "$WORK/test/cvmfsexec" "$TEST_REPO" -- ls "/cvmfs/$TEST_REPO/repo" > "$WORK/test/ls.txt" 2>&1; then
        say "test mount: /cvmfs/$TEST_REPO/repo has $(wc -l < "$WORK/test/ls.txt") entries"
    else
        say "test mount FAILED (the file is installed; this host may not allow it):"; tail -n 5 "$WORK/test/ls.txt" >&2
    fi
fi

# ---- 6. switching is your step -----------------------------------------------------------------------
cat <<NEXT

Installed: $TARGET  (details: $TARGET.info)
The cvmfsexec in use is unchanged. To switch, set in user/config.yaml (keep the old lines as a
comment to switch back), then run one short job before anything large:
  sites:
    crux:
      cvmfs:
        exe: $TARGET
        exe_name: $NAME
Production jobs that name the old file keep using it; the old file stays where it is.
NEXT
