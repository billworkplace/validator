#!/usr/bin/env bash
# Billworkplace PRO — Standalone validator launcher.
#
# Builds and runs the validator container without docker-compose.
# Use this for local-only development when you need the
# KoSIT/Mustang/veraPDF REST API without the production Caddy stack.
#
# Usage:
#   ./run-standalone.sh build      # build the image
#   ./run-standalone.sh up         # start the container
#   ./run-standalone.sh down       # stop & remove the container
#   ./run-standalone.sh logs       # tail container logs
#
# Config via env vars (or a sibling .env file):
#   BWP_VALIDATOR_TOKEN   shared bearer token; required unless the port is
#                         published on loopback only
#   BWP_VALIDATOR_HOST    host interface       (default 127.0.0.1)
#   BWP_VALIDATOR_PORT    host port to publish (default 8080)
#   BWP_VALIDATOR_IMAGE   image tag           (default bwp/validator:local)
#   BWP_VALIDATOR_NAME    container name      (default bwp-validator)
#   BWP_VALIDATOR_MEMORY  memory limit        (default 2g)
#   BWP_VALIDATOR_PIDS    process limit       (default 512)
#   BWP_VALIDATOR_CPUS    CPU limit           (default 2)
#   BWP_VALIDATOR_TMP_SIZE size of the /tmp tmpfs (default 512m)
#
# Without a token the container runs in its development mode, which answers
# anyone who reaches the port; the launcher therefore refuses any binding
# other than a loopback address in that case.

set -euo pipefail

cd "$(dirname "$0")"

if [ -f .env ]; then
    # shellcheck disable=SC1091
    set -a; . ./.env; set +a
fi

IMAGE="${BWP_VALIDATOR_IMAGE:-bwp/validator:local}"
NAME="${BWP_VALIDATOR_NAME:-bwp-validator}"
HOST="${BWP_VALIDATOR_HOST:-127.0.0.1}"
PORT="${BWP_VALIDATOR_PORT:-8080}"
TOKEN="${BWP_VALIDATOR_TOKEN:-}"
# A token of blanks is no token.
if [ -z "$(printf '%s' "$TOKEN" | tr -d '[:space:]')" ]; then
    TOKEN=""
fi

# Loopback literals only: a hostname may resolve to anything.
is_loopback() {
    case "$1" in
        ::1|\[::1\]|0:0:0:0:0:0:0:1) return 0 ;;
    esac
    printf '%s' "$1" | grep -Eq '^127\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$'
}

# docker -p needs an IPv6 address in brackets.
publish_host() {
    case "$1" in
        \[*\]) printf '%s' "$1" ;;
        *:*) printf '[%s]' "$1" ;;
        *) printf '%s' "$1" ;;
    esac
}

cmd="${1:-up}"

case "$cmd" in
    build)
        docker build --platform linux/amd64 -t "$IMAGE" .
        ;;
    up)
        if [ -z "$TOKEN" ] && ! is_loopback "$HOST"; then
            echo "Refusing to publish the validator on ${HOST} without BWP_VALIDATOR_TOKEN." >&2
            echo "Set BWP_VALIDATOR_TOKEN, or bind to 127.0.0.1 / ::1 for local development." >&2
            exit 1
        fi
        if ! is_loopback "$HOST"; then
            # Plain HTTP: the token and every invoice cross the network
            # unencrypted, and Docker's port publishing bypasses host
            # firewalls such as ufw.
            echo "Warning: ${HOST} publishes the validator without TLS. Use compose.yaml with Caddy for anything beyond this machine." >&2
        fi
        if [ -z "$TOKEN" ]; then
            ALLOW_UNAUTHENTICATED=1
            echo "No BWP_VALIDATOR_TOKEN: development mode on ${HOST} only." >&2
        else
            ALLOW_UNAUTHENTICATED=0
        fi
        if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
            docker build --platform linux/amd64 -t "$IMAGE" .
        fi
        docker rm -f "$NAME" >/dev/null 2>&1 || true
        # The token reaches docker through its environment, never the command line.
        export BWP_VALIDATOR_TOKEN="$TOKEN"
        docker run -d \
            --name "$NAME" \
            --restart unless-stopped \
            -p "$(publish_host "$HOST"):${PORT}:8080" \
            --memory "${BWP_VALIDATOR_MEMORY:-2g}" \
            --pids-limit "${BWP_VALIDATOR_PIDS:-512}" \
            --cpus "${BWP_VALIDATOR_CPUS:-2}" \
            --read-only \
            --tmpfs "/tmp:rw,nosuid,nodev,size=${BWP_VALIDATOR_TMP_SIZE:-512m},mode=1777" \
            --tmpfs "/home/validator:rw,nosuid,nodev,size=64m,mode=0700,uid=10001,gid=10001" \
            --security-opt no-new-privileges \
            --cap-drop ALL \
            --log-opt max-size=10m \
            --log-opt max-file=3 \
            -e BWP_VALIDATOR_TOKEN \
            -e "BWP_VALIDATOR_ALLOW_UNAUTHENTICATED=${ALLOW_UNAUTHENTICATED}" \
            -e "JAVA_TOOL_OPTIONS=${JAVA_TOOL_OPTIONS:--Xms64m -Xmx1024m}" \
            -e "BWP_VALIDATOR_MAX_CONCURRENCY=${BWP_VALIDATOR_MAX_CONCURRENCY:-1}" \
            -e "BWP_VALIDATOR_TIMEOUT_SECONDS=${BWP_VALIDATOR_TIMEOUT_SECONDS:-120}" \
            -e "BWP_VALIDATOR_MAX_UPLOAD_MB=${BWP_VALIDATOR_MAX_UPLOAD_MB:-20}" \
            "$IMAGE"
        echo "Validator running on http://$(publish_host "$HOST"):${PORT}"
        echo "Health: curl http://$(publish_host "$HOST"):${PORT}/health"
        ;;
    down)
        docker rm -f "$NAME" >/dev/null 2>&1 || true
        ;;
    logs)
        docker logs -f "$NAME"
        ;;
    *)
        echo "Usage: $0 {build|up|down|logs}" >&2
        exit 2
        ;;
esac
