# Sourced by every example: the paths they use, and how they run ferret.
#
# Change a path for one run:   ATHENA_TEST=/path/to/test.sh examples/atlas/crux_athena_art_test.sh
# Try an example first:        MODE=show   examples/...   lists the job (ferret adopt show), submits nothing
#                              MODE=render examples/...   writes the GlobusIRI bundle, submits nothing
#                              MODE=submit (the default)  submits
# For a GlobusIRI job file (examples/globusiri/) show and render are a dry run (ferret submit --dry-run).

EXAMPLES="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ---- the payloads -------------------------------------------------------------------------------
# PyTorch on fake FashionMNIST-like data (no download, no inputs): shipped with these examples
PYTORCH_TRAINING="${PYTORCH_TRAINING:-$EXAMPLES/pytorch/train_fake_fashion_mnist.py}"
# The RUN3 FullG4MT ttbar ART test of an Athena nightly (on /cvmfs: the script is read where you submit)
ATHENA_TEST="${ATHENA_TEST:-/cvmfs/atlas-nightlies.cern.ch/repo/sw/main_Athena_x86_64-el9-gcc15-opt/2026-11-28T2100/Athena/25.0.82/InstallArea/x86_64-el9-gcc15-opt/bin/test_RUN3_FullG4MT_QS_ttbar_MT.sh}"
# The FastChain ACTS/Fatras integration test: no default, set it to your copy of the test script
FASTCHAIN_TEST="${FASTCHAIN_TEST:-}"
# GlobusIRI's example job files (`globusiri init` copies them to <WORK_DIR>/jobs)
GLOBUSIRI_JOBS="${GLOBUSIRI_JOBS:-${GLOBUSIRI_WORK_DIR:-$HOME/.local/share/globusiri}/jobs}"

# ---- running ferret -----------------------------------------------------------------------------
MODE="${MODE:-submit}"
FERRET="${FERRET:-ferret}"                   # the command; tests point it at their own

# ferret_adopt <site> <option or argument>...: `ferret --site <site> adopt <MODE> ...`. Options only
# `adopt submit` takes are left out for show (--record, --no-retry) and render (--no-retry).
ferret_adopt() {
    local site=$1 a skip=()
    shift
    case "$MODE" in
        show)   skip=(--record --no-retry) ;;
        render) skip=(--no-retry) ;;
        submit) ;;
        *) echo "MODE must be show, render or submit, not '$MODE'" >&2; return 2 ;;
    esac
    local args=()
    for a in "$@"; do
        [[ " ${skip[*]} " == *" $a "* ]] || args+=("$a")
    done
    echo "+ $FERRET --site $site adopt $MODE ${args[*]}" >&2
    $FERRET --site "$site" adopt "$MODE" "${args[@]}"
}

# ferret_submit_job <site> <option or job file>...: `ferret --site <site> submit ...` (a GlobusIRI
# job file as it is); show and render add --dry-run.
ferret_submit_job() {
    local site=$1
    shift
    local args=("$@")
    [ "$MODE" = submit ] || args=(--dry-run "${args[@]}")
    echo "+ $FERRET --site $site submit ${args[*]}" >&2
    $FERRET --site "$site" submit "${args[@]}"
}
