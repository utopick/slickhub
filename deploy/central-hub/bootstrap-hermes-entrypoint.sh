#!/bin/sh
set -eu
exec /opt/hermes/.venv/bin/python /opt/slickhub/bootstrap-hermes.py "$@"
