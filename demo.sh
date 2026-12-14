#!/bin/sh
# The Haltwatch demo in one command. Needs only Docker (with Compose 2.24 or newer) and git.
#
#   ./demo.sh up [--build] [--all] [--yes]   start the demo (--all adds CrewAI, a larger download)
#   ./demo.sh down                           stop it and keep its data
#   ./demo.sh reset [--build] [--yes]        delete all demo data and start again
#   ./demo.sh run <scenario>   run a scenario again: loop dead stuck budget approval video
#   ./demo.sh status           what is running, and the dashboard address
#   ./demo.sh logs [service]   follow the logs (Ctrl+C to stop)
#   ./demo.sh login            where the dashboard login is
#
# up and reset pull the published images (ghcr.io/dhruvilbpatel/haltwatch and
# haltwatch-demo-agents) and build from source only what they can't pull; --build always builds
# from this checkout. Every command is a thin wrapper around docker compose -f
# deploy/demo/compose.yaml -p haltwatch-demo. Settings: HALTWATCH_DEMO_PORT (default 8180),
# HALTWATCH_VERSION (image tag, default latest), HALTWATCH_DEMO_PROJECT (default
# haltwatch-demo), and COMPOSE_FILE to add another Compose file.
set -eu

ROOT=$(cd "$(dirname "$0")" && pwd)
cd "$ROOT"

PROJECT=${HALTWATCH_DEMO_PROJECT:-haltwatch-demo}
DEMO_ENV="deploy/demo/.env"
LOGIN_FILE="deploy/demo/demo-login.txt"
CORE="postgres migrate seed api worker"
AGENTS="support-langgraph support-pydantic support-claude mailer-openai budget-adk looper heartbeat-dead stuck"

say() { printf '%s\n' "$*"; }
fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

# The value of NAME in an env file, without printing it.
env_value() {
    [ -f "$2" ] || return 0
    sed -n "s/^[[:space:]]*$1=//p" "$2" | tail -n 1 | tr -d '\r' | sed "s/^[\"']//; s/[\"'][[:space:]]*\$//; s/[[:space:]]*\$//"
}

PORT=${HALTWATCH_DEMO_PORT:-$(env_value HALTWATCH_DEMO_PORT "$DEMO_ENV")}
PORT=${PORT:-8180}
VERSION=${HALTWATCH_VERSION:-$(env_value HALTWATCH_VERSION "$DEMO_ENV")}
export HALTWATCH_VERSION="${VERSION:-latest}"
IMAGES="ghcr.io/dhruvilbpatel/haltwatch:$HALTWATCH_VERSION ghcr.io/dhruvilbpatel/haltwatch-demo-agents:$HALTWATCH_VERSION"
export HALTWATCH_DEMO_PORT="$PORT"
URL="http://127.0.0.1:$PORT"
# Without build attestations a rebuild from cache gives the same image ID, so running up again
# leaves the running containers alone instead of recreating them.
export BUILDX_NO_DEFAULT_ATTESTATIONS=1

dc() {
    if [ -n "${COMPOSE_FILE:-}" ]; then
        docker compose -p "$PROJECT" "$@"
    else
        docker compose -f "$ROOT/deploy/demo/compose.yaml" -p "$PROJECT" "$@"
    fi
}

# Exit 0 if a Compose version string is 2.24 or newer, else 1. Prints nothing.
compose_version_ok() {
    v=${1#v}
    major=${v%%.*}
    rest=${v#*.}
    [ "$rest" != "$v" ] || return 1
    minor=${rest%%[!0-9]*}
    case $major in '' | *[!0-9]*) return 1 ;; esac
    case $minor in '' | *[!0-9]*) return 1 ;; esac
    [ "$major" -gt 2 ] && return 0
    [ "$major" -eq 2 ] && [ "$minor" -ge 24 ]
}

check_project() {
    case $PROJECT in
        haltwatch-demo* | haltwatch-accept-*) ;;
        *) fail "refusing: the project \"$PROJECT\" is not a demo project. HALTWATCH_DEMO_PROJECT must start with haltwatch-demo or haltwatch-accept-." ;;
    esac
}

check_docker() {
    command -v docker >/dev/null 2>&1 ||
        fail "Docker is not installed. Install Docker Desktop (or Docker Engine) and try again."
    docker info >/dev/null 2>&1 ||
        fail "Docker is not running. Start Docker Desktop (or the Docker service) and try again."
    version=$(docker compose version --short 2>/dev/null || true)
    compose_version_ok "$version" ||
        fail "The demo needs Docker Compose 2.24 or newer (found: ${version:-none}). Update Docker and try again."
}

port_in_use() {
    if command -v nc >/dev/null 2>&1; then
        nc -z 127.0.0.1 "$PORT" >/dev/null 2>&1
    elif command -v bash >/dev/null 2>&1; then
        bash -c "exec 3<>/dev/tcp/127.0.0.1/$PORT" >/dev/null 2>&1
    else
        return 1 # no way to probe: docker reports a taken port itself
    fi
}

check_port() {
    # Our own api already holds the port when the demo is running.
    if [ -n "$(dc ps --status running -q api 2>/dev/null)" ]; then
        return 0
    fi
    if port_in_use; then
        fail "Port $PORT is already in use. Stop whatever uses it, or pick another port: HALTWATCH_DEMO_PORT=8181 ./demo.sh up"
    fi
}

sha() {
    if command -v sha256sum >/dev/null 2>&1; then sha256sum; else shasum -a 256; fi
}

# Warn when the demo reuses the dev bot's Telegram token (only one Haltwatch may poll a bot).
check_token() {
    [ -f "$DEMO_ENV" ] && [ -f .env ] || return 0
    [ -n "$(env_value HALTWATCH_TELEGRAM_BOT_TOKEN "$DEMO_ENV")" ] || return 0
    demo_hash=$(env_value HALTWATCH_TELEGRAM_BOT_TOKEN "$DEMO_ENV" | sha)
    main_hash=$(env_value HALTWATCH_TELEGRAM_BOT_TOKEN .env | sha)
    [ "$demo_hash" = "$main_hash" ] || return 0
    say "Warning: $DEMO_ENV uses the same Telegram bot token as .env."
    say "Only one Haltwatch can use a bot at a time. Create a second bot with @BotFather for the demo."
    if [ "$YES" = 0 ] && [ -t 0 ]; then
        printf 'Type yes to continue anyway: '
        read -r answer || answer=""
        [ "$answer" = "yes" ] || fail "Stopped. Nothing was started."
    fi
}

# Everything that can fail before the demo changes: the checks and the image build.
prepare_up() {
    profiles=""
    agents=$AGENTS
    if [ "$ALL" = 1 ]; then
        export HALTWATCH_DEMO_WITH_CREWAI=1
        profiles="--profile all"
        agents="$agents support-crewai"
    fi
    export HALTWATCH_DEMO_PUBLIC_URL="$URL"
    check_project
    check_docker
    check_port
    check_token
    say "Starting the Haltwatch demo (the first start downloads two images and takes a few minutes)..."
    get_images
}

# The two images, before anything changes: pulled when published, else built from this checkout.
# (Two phases in start_up after this: --wait would count the agents that run once and exit as a
# failure.)
get_images() {
    if [ "$BUILD" = 0 ]; then
        say "Downloading the published images..."
        dc pull --ignore-pull-failures postgres migrate looper || true
        missing=0
        for image in $IMAGES; do
            docker image inspect "$image" >/dev/null 2>&1 || missing=1
        done
        if [ "$missing" = 0 ]; then
            # The published agents image has no CrewAI: --all builds it here (the build is on
            # support-langgraph; every agent shares the image).
            [ "$ALL" = 1 ] || return 0
            say "Building the demo agents with CrewAI (--all)..."
            dc build support-langgraph ||
                fail "Building the demo images failed. Check your internet connection and try again."
            return 0
        fi
        say "The published images aren't available; building them from this checkout instead..."
    fi
    dc build || fail "Building the demo images failed. Check your internet connection and try again."
}

start_up() {
    # shellcheck disable=SC2086 # CORE is a list of service names
    dc up --wait $CORE ||
        fail "The demo did not start. See what went wrong with: ./demo.sh logs"
    # shellcheck disable=SC2086 # profiles and agents are lists of words
    dc $profiles up -d $agents ||
        fail "The demo agents did not start. See what went wrong with: ./demo.sh logs"
    dc cp seed:/demo-secrets/login.txt "$LOGIN_FILE" >/dev/null ||
        fail "Could not copy the login out of the demo. See: ./demo.sh logs seed"
    chmod 600 "$LOGIN_FILE"
    say ""
    say "The Haltwatch demo is running: $URL"
    say "Your login (email and password) is in: $LOGIN_FILE"
    say ""
    say "Next steps:"
    say "  1. Open $URL and sign in with the email and password from that file."
    say "  2. Watch Agents and Incidents: runs show within a minute, and a loop, a budget stop,"
    say "     an approval and a dead agent within about 3 minutes."
    say "  3. Replay a scenario with ./demo.sh run loop, check with ./demo.sh status, stop with ./demo.sh down."
}

cmd_up() {
    prepare_up
    start_up
}

cmd_down() {
    check_project
    dc --profile video --profile all down
    say "The demo is stopped. Its data is kept: ./demo.sh up starts it again."
}

cmd_reset() {
    check_project
    if [ "$YES" = 0 ]; then
        printf 'This deletes all demo data (agents, runs, the login). Type yes to continue: '
        read -r answer || answer=""
        [ "$answer" = "yes" ] || fail "Nothing was deleted."
    fi
    # Check and build first: a failed build or a network error keeps the old demo data.
    prepare_up
    dc --profile video --profile all down -v --remove-orphans
    rm -f "$LOGIN_FILE"
    start_up
}

cmd_run() {
    check_project
    profiles=""
    case ${1:-} in
        loop) service=looper ;;
        dead) service=heartbeat-dead ;;
        stuck) service=stuck ;;
        budget) service=budget-adk ;;
        approval) service=mailer-openai ;;
        video) service=runaway profiles="--profile video" ;;
        *) fail "Usage: ./demo.sh run <loop|dead|stuck|budget|approval|video>" ;;
    esac
    # shellcheck disable=SC2086 # profiles is a list of words
    dc $profiles up -d --force-recreate --no-deps "$service"
    say "Started $service. Follow it with: ./demo.sh logs $service"
}

cmd_status() {
    check_project
    dc --profile video --profile all ps
    say ""
    say "Dashboard: $URL (login in $LOGIN_FILE)"
}

cmd_logs() {
    check_project
    dc --profile video --profile all logs -f "$@"
}

cmd_login() {
    if [ -f "$LOGIN_FILE" ]; then
        say "Your demo login is in: $ROOT/$LOGIN_FILE"
        say "Open it in a text editor; it holds the dashboard address, the email and the password."
    else
        say "No login file yet at: $ROOT/$LOGIN_FILE"
        say "Run ./demo.sh up to create it."
    fi
}

usage() {
    sed -n '3,10p' "$0" | sed 's/^# \{0,1\}//'
}

ALL=0
BUILD=0
YES=0
command=${1:-}
if [ $# -gt 0 ]; then shift; fi

case $command in
    up | reset)
        for arg in "$@"; do
            case $arg in
                --all)
                    if [ "$command" != up ]; then fail "Unknown option: $arg"; fi
                    ALL=1
                    ;;
                --build) BUILD=1 ;;
                --yes) YES=1 ;;
                *) fail "Unknown option: $arg" ;;
            esac
        done
        if [ "$command" = up ]; then cmd_up; else cmd_reset; fi
        ;;
    down) cmd_down ;;
    run) cmd_run "$@" ;;
    status) cmd_status ;;
    logs) cmd_logs "$@" ;;
    login) cmd_login ;;
    _compose-version-ok) compose_version_ok "${1:-}" ;;
    -h | --help | help) usage ;;
    *)
        usage
        exit 1
        ;;
esac
