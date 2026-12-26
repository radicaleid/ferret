# Ferret's shell settings.  Use:  source /path/to/ferret/setup.sh
#
# A project on top of Ferret (HPC_benchmark, ...) has its own setup.sh with the same Ferret lines;
# use that one there instead.

# GlobusIRI's work area: its config/sites.yaml, tokens/, runs/. Set it here when it is not
# GlobusIRI's default (python3 -c 'from globusiri.paths import work_dir_source; print(work_dir_source())').
# export GLOBUSIRI_WORK_DIR=/path/to/globusiri_work

# this repository's folder: where this file is (works however it is sourced)
export FERRET_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"

# Ferret (sites, adopt, submit, status, record, tokens)
export FERRET_HOME=$FERRET_DIR/ferret_local                  # Ferret's editable configs, user/config.yaml, user/discovered/
export FERRET_RESULTS_DIR=$FERRET_DIR/results                # results/<run>: run.json and the job's files
export FERRET_BUNDLE_DIR=$FERRET_DIR/bundles                 # bundles ferret writes (adopt, discovery)

# GlobusIRI's sites.yaml, also reachable from Ferret's user/ folder: one file (GlobusIRI's), two
# places to open it. Nothing reads the link; every tool still finds the file in GlobusIRI's folder.
if [ -n "${GLOBUSIRI_WORK_DIR:-}" ]; then
    GLOBUSIRI_SITES_YAML=$GLOBUSIRI_WORK_DIR/config/sites.yaml
    GLOBUSIRI_SITES_LINK=$FERRET_HOME/user/globusiri_sites.yaml
    if [ -L "$GLOBUSIRI_SITES_LINK" ] || [ ! -e "$GLOBUSIRI_SITES_LINK" ]; then
        mkdir -p "$FERRET_HOME/user"
        ln -sfn "$GLOBUSIRI_SITES_YAML" "$GLOBUSIRI_SITES_LINK"   # (re)points an existing link; never replaces a file
    else
        echo "setup.sh: $GLOBUSIRI_SITES_LINK is a file, not a link: left as it is (GlobusIRI reads $GLOBUSIRI_SITES_YAML)" >&2
    fi
    [ -e "$GLOBUSIRI_SITES_YAML" ] || echo "setup.sh: $GLOBUSIRI_SITES_YAML does not exist yet: the link points nowhere until it does (globusiri init)" >&2
    unset GLOBUSIRI_SITES_YAML GLOBUSIRI_SITES_LINK
else
    echo "setup.sh: GLOBUSIRI_WORK_DIR is not set: GlobusIRI uses its default work area, and no link to its sites.yaml is made" >&2
fi

# export FERRET_SITE=perlmutter                          # ferret's default site profile (configs/defaults: crux)
# export FERRET_CREATE_PATHS=0                          # vet/submit/site paths: only check GlobusIRI paths, create none
# export FERRET_PRESETS=none                            # adopt: no environment preset (sites default to atlas)

# uv's cache and this environment are often on different file systems on HPC: copy instead of hard links.
export UV_LINK_MODE=copy

# Put this repository's environment first on PATH, so `ferret` and `globusiri` work without `uv run`, and so do the commands Ferret prints (e.g. "globusiri iri login ...").
# The environment is made by `uv sync --extra iri`; run it again after pulling changes (`uv run ...` does it itself).
if [ -x "$FERRET_DIR/.venv/bin/ferret" ]; then
    case ":$PATH:" in
        *":$FERRET_DIR/.venv/bin:"*) ;;                              # already there (setup.sh sourced twice)
        *) export PATH="$FERRET_DIR/.venv/bin:$PATH" ;;
    esac
else
    echo "setup.sh: no $FERRET_DIR/.venv yet: run 'cd $FERRET_DIR && uv sync --extra iri', then source setup.sh again" >&2
fi
