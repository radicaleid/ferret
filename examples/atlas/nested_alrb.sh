#!/bin/bash
# nested_alrb.sh: run a job script inside ALRB's container, started from inside Ferret's container,
# the way a PanDA pilot or an Athena transform's container step does it (setupATLAS -c IMAGE -r).
#
#   nested_alrb.sh [options] -- SCRIPT [ARGS...]
#
#   --image IMAGE        ALRB's container (default el9)
#   --alrb-opt OPT       one more setupATLAS option; repeat it, e.g. --alrb-opt -e --alrb-opt -C
#                        (pilot style: apptainer --containall)
#   --mount DIR          one more folder for the inner container (setupATLAS -m); Ferret's own binds
#                        come in anyway (apptainer inherits APPTAINER_BIND)
#   --setup CMD          a command run inside, before SCRIPT; repeat it (e.g. asetup Athena,25.0.82)
#   --env NAME           carry this variable in; repeat it. ALRB starts the container with a clean
#                        environment, so the values are written into the payload file. FERRET_RUN_DIR
#                        and FERRET_TASK are always carried.
#   --dry-run            print the payload and the setupATLAS call; start nothing
#
# SCRIPT: a path, or a name looked up in $FERRET_RUN_DIR (where `ferret adopt --upload` puts files).
# Exit status: SCRIPT's own (read back from a file, not from setupATLAS); 2 for bad options; 3 when
# ALRB or SCRIPT is missing; 4 when the container never ran SCRIPT.

# ---- start-up: always run as this script's own bash process (also when sourced from bash or zsh) ----
if [ -n "${ZSH_VERSION:-}" ]; then
    case "${ZSH_EVAL_CONTEXT:-}" in
        *:file*) eval 'bash "${(%):-%x}" "$@"'; return $? ;;     # sourced from zsh: own process
        *) eval 'exec bash "${(%):-%x}" "$@"' ;;                 # run by `zsh FILE`
    esac
elif [ -n "${BASH_VERSION:-}" ]; then
    if [ "${BASH_SOURCE[0]}" != "$0" ]; then bash "${BASH_SOURCE[0]}" "$@"; return $?; fi
else
    case "${0##*/}" in
        sh|dash|ksh|-sh|-dash|-ksh) echo "nested_alrb.sh: source it from bash or zsh, or run it" >&2
                                    return 2 2>/dev/null || exit 2 ;;
    esac
    exec bash "$0" "$@"                                          # run by `sh FILE`
fi

say() { echo "[nested_alrb] $*"; }
err() { echo "[nested_alrb] ERROR: $*" >&2; }

# ---- options -------------------------------------------------------------------------------------
IMAGE=el9
ALRB_OPTS=()            # extra setupATLAS options, as given
SETUP_CMDS=()           # commands run inside before the script
CARRY=(FERRET_RUN_DIR FERRET_TASK)   # variables written into the payload
DRY_RUN=0
SCRIPT=""
SCRIPT_ARGS=()

parse_args() {          # fills the settings above; returns 2 on a bad option
    while [ $# -gt 0 ]; do
        case "$1" in
            --image)    [ $# -ge 2 ] || { err "--image needs a value"; return 2; }; IMAGE=$2; shift 2 ;;
            --alrb-opt) [ $# -ge 2 ] || { err "--alrb-opt needs a value"; return 2; }; ALRB_OPTS+=("$2"); shift 2 ;;
            --mount)    [ $# -ge 2 ] || { err "--mount needs a folder"; return 2; }; ALRB_OPTS+=(-m "$2"); shift 2 ;;
            --setup)    [ $# -ge 2 ] || { err "--setup needs a command"; return 2; }; SETUP_CMDS+=("$2"); shift 2 ;;
            --env)      [ $# -ge 2 ] || { err "--env needs a name"; return 2; }; CARRY+=("$2"); shift 2 ;;
            --dry-run)  DRY_RUN=1; shift ;;
            --)         shift; break ;;
            *)          err "unknown option '$1' (the script comes after --)"; return 2 ;;
        esac
    done
    [ $# -ge 1 ] || { err "no script given (nested_alrb.sh [options] -- SCRIPT [ARGS...])"; return 2; }
    SCRIPT=$1; shift
    SCRIPT_ARGS=("$@")
    return 0
}

# resolve_script: SCRIPT as an absolute path (as given, else in $FERRET_RUN_DIR); returns 3 if missing
resolve_script() {
    local candidate
    for candidate in "$SCRIPT" "${FERRET_RUN_DIR:+$FERRET_RUN_DIR/$SCRIPT}"; do
        if [ -n "$candidate" ] && [ -f "$candidate" ]; then
            SCRIPT=$(cd "$(dirname "$candidate")" && pwd)/$(basename "$candidate")
            return 0
        fi
    done
    err "script not found: $SCRIPT (also looked in \$FERRET_RUN_DIR=${FERRET_RUN_DIR:-unset})"
    return 3
}

alrb_setup_file() {     # the file setupATLAS sources
    printf '%s\n' "${ATLAS_LOCAL_ROOT_BASE:-/cvmfs/atlas.cern.ch/repo/ATLASLocalRootBase}/user/atlasLocalSetup.sh"
}

# write_payload FILE RCFILE: the script run inside the container. Values are written in (ALRB cleans
# the environment); the setup commands and the script run in this order, and the script's exit
# code goes to RCFILE.
write_payload() {
    local file=$1 rcfile=$2 name i
    {
        echo "# written by nested_alrb.sh: runs inside ALRB's $IMAGE container"
        for name in "${CARRY[@]}"; do
            [ -n "${!name+set}" ] && printf 'export %s=%q\n' "$name" "${!name}"
        done
        printf 'cd %q 2>/dev/null || cd /srv\n' "$PWD"
        echo 'source "${ATLAS_LOCAL_ROOT_BASE:-/cvmfs/atlas.cern.ch/repo/ATLASLocalRootBase}/user/atlasLocalSetup.sh" -q'
        for i in "${!SETUP_CMDS[@]}"; do            # a failing setup step ends the payload with 98
            printf '%s || { echo "[nested_alrb] setup step %d failed" >&2; echo 98 > %q; exit 98; }\n' \
                "${SETUP_CMDS[$i]}" "$((i + 1))" "$rcfile"
        done
        printf 'echo "[nested_alrb] inside: $(grep -h ^PRETTY_NAME= /etc/os-release | cut -d= -f2- | tr -d \\") in $(pwd)"\n'
        printf 'bash %q' "$SCRIPT"
        printf ' %q' "${SCRIPT_ARGS[@]}"
        printf '\necho $? > %q\n' "$rcfile"
    } > "$file"
}

main() {
    parse_args "$@" || return $?
    resolve_script || return $?
    local alrb payload rcfile rc
    alrb=$(alrb_setup_file)
    if [ "$DRY_RUN" != 1 ] && [ ! -r "$alrb" ]; then
        err "no ALRB at $alrb (is /cvmfs mounted?)"
        return 3
    fi
    payload="$PWD/nested_alrb_payload.${FERRET_TASK:-0}.sh"
    rcfile="$PWD/nested_alrb_rc.${FERRET_TASK:-0}"
    rm -f "$rcfile"
    write_payload "$payload" "$rcfile" || { err "cannot write $payload"; return 3; }
    say "image $IMAGE; setupATLAS options: ${ALRB_OPTS[*]:-(none)}; script: $SCRIPT ${SCRIPT_ARGS[*]}"
    if [ "$DRY_RUN" = 1 ]; then
        say "dry run: would run: source $alrb -c $IMAGE ${ALRB_OPTS[*]} -r 'bash $payload'"
        say "the payload:"
        sed 's/^/    /' "$payload"
        rm -f "$payload"
        return 0
    fi
    # a subshell: ALRB's settings, and any exit it makes, stay there
    ( export ALRB_CONT_RUNPAYLOAD="bash $payload"; source "$alrb" -c "$IMAGE" "${ALRB_OPTS[@]}" )
    rc=$?
    if [ ! -s "$rcfile" ]; then
        err "the container never finished the script (setupATLAS exit $rc); see the lines above"
        return 4
    fi
    rc=$(cat "$rcfile")
    say "script exit code inside the container: $rc"
    return "$rc"
}

main "$@"
