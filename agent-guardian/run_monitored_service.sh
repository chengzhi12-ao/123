#!/bin/sh
set -e

SERVICE_WORKDIR="${SERVICE_WORKDIR:-/app/service}"
SERVICE_START_COMMAND="${SERVICE_START_COMMAND:-}"

if [ -z "$SERVICE_START_COMMAND" ]; then
  echo "SERVICE_START_COMMAND is empty" >&2
  exit 1
fi

cd "$SERVICE_WORKDIR"

exec sh -c "$SERVICE_START_COMMAND"
