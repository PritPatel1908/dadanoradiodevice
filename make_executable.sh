#!/bin/bash
# Make service install/uninstall scripts executable on Unix-like systems
set -e

# Ensure we are in the device directory
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$SCRIPT_DIR"

chmod +x install_service.sh uninstall_service.sh
chmod +x install_service.sh || true
chmod +x uninstall_service.sh || true

echo "Made executable: install_service.sh uninstall_service.sh"
