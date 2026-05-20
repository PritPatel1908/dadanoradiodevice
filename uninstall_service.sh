#!/bin/bash
# Uninstallation script for DadaNoRadio Device Service

echo "=================================="
echo "DadaNoRadio Device Service Uninstall"
echo "=================================="
echo ""

# Determine whether to prefix commands with sudo and avoid password prompts when possible
if [ "$EUID" -ne 0 ]; then
    if command -v sudo >/dev/null 2>&1; then
        # Prefer non-interactive sudo (-n) when it won't prompt for a password
        if sudo -n true 2>/dev/null; then
            SUDO="sudo -n"
        else
            echo "Note: sudo may require a password. Run this script as root to avoid prompts."
            SUDO="sudo"
        fi
    else
        echo "No sudo available; please run as root to manage system services."
        SUDO=""
    fi
else
    SUDO=""
fi

# Detect if systemd/systemctl is available and running; if not, skip service operations
HAVE_SYSTEMD=0
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
    HAVE_SYSTEMD=1
fi

read -p "Are you sure you want to uninstall the service? (y/n): " CONFIRM
if [ "$CONFIRM" != "y" ] && [ "$CONFIRM" != "Y" ]; then
    echo "Uninstallation cancelled."
    exit 0
fi

echo ""
SERVICE_NAME="dadanoradio.service"
UNIT_PATH="/etc/systemd/system/$SERVICE_NAME"

echo "Step 1: Stopping service (if running)..."
if [ "$HAVE_SYSTEMD" -ne 1 ]; then
    echo "- systemd/systemctl not available on this system; skipping service stop."
else
    if $SUDO systemctl list-units --type=service --all | grep -q "$SERVICE_NAME"; then
        if $SUDO systemctl is-active --quiet "$SERVICE_NAME"; then
            # Try polite stop first
            $SUDO systemctl stop "$SERVICE_NAME" && echo "✓ Service stop requested." || echo "! systemctl stop returned non-zero." 

            # Wait up to 10s for service to exit
            i=0
            while [ $i -lt 10 ]; do
                if ! $SUDO systemctl is-active --quiet "$SERVICE_NAME"; then
                    echo "✓ Service stopped!"
                    break
                fi
                sleep 1
                i=$((i+1))
            done

            # If still active, escalate via systemctl kill (SIGTERM)
            if $SUDO systemctl is-active --quiet "$SERVICE_NAME"; then
                echo "Service did not stop; sending SIGTERM to unit..."
                $SUDO systemctl kill --signal=TERM "$SERVICE_NAME" || true
                sleep 2
            fi

            # If still active after TERM, force kill (SIGKILL)
            if $SUDO systemctl is-active --quiet "$SERVICE_NAME"; then
                echo "Service still active; sending SIGKILL to unit..."
                $SUDO systemctl kill --signal=KILL "$SERVICE_NAME" || true
                sleep 1
            fi

            if $SUDO systemctl is-active --quiet "$SERVICE_NAME"; then
                echo "! Failed to stop service (still active). Check 'sudo journalctl -u $SERVICE_NAME'"
            fi
        else
            echo "- Service is not active."
        fi
    else
        echo "- Service unit not found (may already be removed)."
    fi
fi

echo ""
echo "Step 2: Disabling service..."
$SUDO systemctl disable "$SERVICE_NAME" >/dev/null 2>&1 && echo "✓ Service disabled!" || echo "- Service may not be installed or was already disabled."

echo ""
echo "Step 3: Removing service file..."
if [ -f "$UNIT_PATH" ]; then
    $SUDO rm -f "$UNIT_PATH" && echo "✓ Service file removed!" || echo "! Failed to remove service file (check permissions)."
else
    echo "- No unit file at $UNIT_PATH"
fi

echo ""
echo "Step 4: Reloading systemd daemon..."
$SUDO systemctl daemon-reload && $SUDO systemctl reset-failed && echo "✓ Systemd reloaded!" || echo "! Failed to reload systemd."

echo ""
echo "=================================="
echo "Uninstallation Complete!"
echo "=================================="
echo ""
echo "Note: config.json and local database files are preserved."
echo "To remove all data, manually delete the 'device' folder."
echo ""
