#!/usr/bin/env bash
# Run once on the sending host when deploying the Hermes Feishu notifier.
# This setting is shared by all plugins in the selected Hermes profile.
set -eu
exec "${HERMES_BIN:-hermes}" config set plugins.load_timeout_seconds 60
