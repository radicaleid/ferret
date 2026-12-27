# Ferret's shell settings.  Use:  source /path/to/ferret/setup.sh
#
# Dry run:  FERRET_SETUP_DRY_RUN=1 source setup.sh  prints the variables, PATH change and link this
# file would make, and changes nothing. (An environment variable, not an argument: a sourced file
# sees its caller's arguments, so a script run as `./run.sh --dry-run` would get a dry setup.)
#
# A project on top of Ferret (HPC_benchmark, ...) has its own setup.sh with the same Ferret lines;
# use that one there instead. Your own values (GLOBUSIRI_WORK_DIR, FERRET_SITE, ...) can also come
# from a .env file: see .env.example.

# GlobusIRI's work area: its config/sites.yaml, tokens/, runs/. Set it here when it is not
# GlobusIRI's default (python3 -c 'from globusiri.paths import work_dir_source; print(work_dir_source())').
# export GLOBUSIRI_WORK_DIR=/path/to/globusiri_work

_ferret_dry_run=0
[ "${FERRET_SETUP_DRY_RUN:-0}" = 1 ] && _ferret_dry_run=1

# _ferret_set NAME VALUE: export it, or (dry run) say what it would be
_ferret_set() {
    if [ "$_ferret_dry_run" = 1 ]; then echo "setup.sh (dry run): would export $1=$2"; else export "$1=$2"; fi
}
# _ferret_do CMD...: run a command that changes files, or (dry run) say what it would run
_ferret_do() {
    if [ "$_ferret_dry_run" = 1 ]; then echo "setup.sh (dry run): would run: $*"; else "$@"; fi
}

# this repository's folder: where this file is (works however it is sourced)
_ferret_dir="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
_ferret_home="$_ferret_dir/ferret_local"
_ferret_set FERRET_DIR "$_ferret_dir"

# Ferret (sites, adopt, submit, status, record, tokens)
_ferret_set FERRET_HOME "$_ferret_home"                                       # editable configs, user/config.yaml, user/discovered/
_ferret_set FERRET_RESULTS_DIR "$_ferret_dir/results"                        # results/<run>: run.json and the job's files
_ferret_set FERRET_BUNDLE_DIR "$_ferret_dir/bundles"                        # bundles ferret writes (adopt, discovery)

# GlobusIRI's sites.yaml, also reachable from Ferret's user/ folder: one file (GlobusIRI's), two
# places to open it. Nothing reads the link; every tool still finds the file in GlobusIRI's folder.
if [ -n "${GLOBUSIRI_WORK_DIR:-}" ]; then
    _sites_yaml=$GLOBUSIRI_WORK_DIR/config/sites.yaml
    _sites_link=$_ferret_home/user/globusiri_sites.yaml
    if [ -L "$_sites_link" ] || [ ! -e "$_sites_link" ]; then
        _ferret_do mkdir -p "$_ferret_home/user"
        _ferret_do ln -sfn "$_sites_yaml" "$_sites_link"     # (re)points an existing link; never replaces a file
    else
        echo "setup.sh: $_sites_link is a file, not a link: left as it is (GlobusIRI reads $_sites_yaml)" >&2
    fi
    [ -e "$_sites_yaml" ] || echo "setup.sh: $_sites_yaml does not exist yet: the link points nowhere until it does (globusiri init)" >&2
    unset _sites_yaml _sites_link
else
    echo "setup.sh: GLOBUSIRI_WORK_DIR is not set: GlobusIRI uses its default work area, and no link to its sites.yaml is made" >&2
fi

# export FERRET_SITE=perlmutter                          # ferret's default site profile (configs/defaults: crux)
# export FERRET_CREATE_PATHS=0                          # vet/submit/site paths: only check GlobusIRI paths, create none
# export FERRET_PRESETS=none                            # adopt: no environment preset (sites default to atlas)

# uv's cache and this environment are often on different file systems on HPC: copy instead of hard links.
_ferret_set UV_LINK_MODE copy

# Put this repository's environment first on PATH, so `ferret` and `globusiri` work without `uv run`, and so do
# the commands Ferret prints (e.g. "globusiri iri login ..."). The environment is made by `uv sync --extra iri`;
# run it again after pulling changes (`uv run ...` does it itself).
if [ -x "$_ferret_dir/.venv/bin/ferret" ]; then
    case ":$PATH:" in
        *":$_ferret_dir/.venv/bin:"*) ;;                              # already there (setup.sh sourced twice)
        *) _ferret_set PATH "$_ferret_dir/.venv/bin:$PATH" ;;
    esac
else
    echo "setup.sh: no $_ferret_dir/.venv yet: run 'cd $_ferret_dir && uv sync --extra iri', then source setup.sh again" >&2
fi

unset -f _ferret_set _ferret_do
unset _ferret_dry_run _ferret_dir _ferret_home
