# shellcheck shell=bash
# The shell of a session's commands: Claude Code runs this file before each one (its CLAUDE_ENV_FILE), klaude-checkout
# before a setup script. It defines nvm, and puts the Node version the folder's .nvmrc names first on the PATH when that
# is installed; otherwise the image's Node stays. --no-use: nvm would else make the first version installed the default
# of every repository.
# shellcheck source=/dev/null
. /opt/nvm/nvm.sh --no-use
nvm use --silent >/dev/null 2>&1 || :
