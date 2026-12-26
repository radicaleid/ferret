# Sourced by every example: the paths they use, and how they run ferret.
#
# Change a path for one run:   ATHENA_TEST=/path/to/test.sh examples/atlas/crux_athena_art_test.sh
# Try an example first:        MODE=show    examples/...  lists the job (ferret adopt show), submits nothing
#                              MODE=dry-run examples/...  checks everything and prints what would be
#                                                         submitted (adopt submit --dry-run); writes nothing
#                              MODE=render  examples/...  writes the GlobusIRI bundle, submits nothing
#                              MODE=submit (the default)  submits
# For a GlobusIRI job file (examples/globusiri/) show, dry-run and render are `ferret submit --dry-run`.

EXAMPLES="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ---- the payloads -------------------------------------------------------------------------------
# PyTorch on fake FashionMNIST-like data (no download, no inputs): shipped with these examples
PYTORCH_TRAINING="${PYTORCH_TRAINING:-$EXAMPLES/pytorch/train_fake_fashion_mnist.py}"
# The RUN3 FullG4MT ttbar ART test of an Athena nightly: no default, as nightlies come and go. On /cvmfs
# (read where you submit), e.g. /cvmfs/atlas-nightlies.cern.ch/repo/sw/main_Athena_x86_64-el9-gcc15-opt/
#   <nightly>/Athena/<version>/InstallArea/x86_64-el9-gcc15-opt/bin/test_RUN3_FullG4MT_QS_ttbar_MT.sh
ATHENA_TEST="${ATHENA_TEST:-}"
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
    local action=$MODE extra=()
    case "$MODE" in
        show)    skip=(--record --no-retry) ;;
        render)  skip=(--no-retry) ;;
        dry-run) action=submit; extra=(--dry-run) ;;
        submit)  ;;
        *) echo "MODE must be show, dry-run, render or submit, not '$MODE'" >&2; return 2 ;;
    esac
    local args=()
    for a in "$@"; do
        [[ " ${skip[*]} " == *" $a "* ]] || args+=("$a")
    done
    echo "+ $FERRET --site $site adopt $action ${extra[*]} ${args[*]}" >&2
    $FERRET --site "$site" adopt "$action" "${extra[@]}" "${args[@]}"
}

# ferret_submit_job <site> <option or job file>...: `ferret --site <site> submit ...` (a GlobusIRI
# job file as it is); show, dry-run and render add --dry-run.
ferret_submit_job() {
    local site=$1
    shift
    local args=("$@")
    [ "$MODE" = submit ] || args=(--dry-run "${args[@]}")
    echo "+ $FERRET --site $site submit ${args[*]}" >&2
    $FERRET --site "$site" submit "${args[@]}"
}
