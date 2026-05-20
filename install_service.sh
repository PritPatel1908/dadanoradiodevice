#!/bin/bash
# Installation script for DadaNoRadio Device Service

echo "=================================="
echo "DadaNoRadio Device Service Setup"
echo "=================================="
echo ""

# Get the directory where this script is located
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$SCRIPT_DIR"

# Get current user
CURRENT_USER=$(whoami)

# Check if running with sudo
if [ "$EUID" -eq 0 ]; then
    echo "Please run this script WITHOUT sudo."
    echo "The script will ask for sudo password when needed."
    exit 1
fi

# Get server URL
echo "Enter Server URL (e.g., http://att.easytimeonline.in:9000):"
read -p "Server URL: " SERVER_URL

# Validate server URL is not empty
if [ -z "$SERVER_URL" ]; then
    echo "Error: Server URL cannot be empty!"
    exit 1
fi

# Remove trailing slash if present
SERVER_URL="${SERVER_URL%/}"

# Get device ID
echo ""
echo "Enter Device ID (e.g., B-0001):"
read -p "Device ID: " DEVICE_ID

# Validate device ID is not empty
if [ -z "$DEVICE_ID" ]; then
    echo "Error: Device ID cannot be empty!"
    exit 1
fi

echo ""
echo "Configuration:"
echo "  Server URL: $SERVER_URL"
echo "  Device ID : $DEVICE_ID"
echo "  Install Path: $SCRIPT_DIR"
echo "  User: $CURRENT_USER"
echo ""

read -p "Is this correct? (y/n): " CONFIRM
if [ "$CONFIRM" != "y" ] && [ "$CONFIRM" != "Y" ]; then
    echo "Installation cancelled."
    exit 0
fi

echo ""
echo "Step 1: Updating config.json..."

# Create config.json with the provided values
cat > config.json << EOF
{
    "server_url": "$SERVER_URL",
    "device_id": "$DEVICE_ID"
}
EOF

echo "✓ Config file created successfully!"

echo ""
echo "Step 2: Creating systemd service file..."

# Detect Python path (prefer venv if exists)
if [ -f "venv/bin/python" ] || [ -f "venv/bin/python3" ]; then
    PYTHON_PATH="$SCRIPT_DIR/venv/bin/python3"
    echo "  Using virtual environment Python: $PYTHON_PATH"
elif command -v python3 &> /dev/null; then
    PYTHON_PATH=$(which python3)
    echo "  Using system Python: $PYTHON_PATH"
else
    echo "Error: Python 3 not found!"
    exit 1
fi

# Create the service file
cat > dadanoradio.service << EOF
[Unit]
Description=DadaNoRadio Device Service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$CURRENT_USER
WorkingDirectory=$SCRIPT_DIR
ExecStart=$PYTHON_PATH $SCRIPT_DIR/main.py --play
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal

# Ensure systemd stops the whole control group and gives the service a chance
# to shutdown gracefully. ExecStop sends SIGTERM to the main PID; systemd will
# escalate to SIGKILL if the process doesn't exit within TimeoutStopSec.
Environment="PYTHONUNBUFFERED=1"
ExecStop=/bin/kill -s TERM $MAINPID
KillMode=control-group
KillSignal=TERM
TimeoutStopSec=20

[Install]
WantedBy=multi-user.target
EOF

echo "✓ Service file created!"

echo ""
echo "Step 3: Installing systemd service..."

# Copy service file to systemd directory
sudo cp dadanoradio.service /etc/systemd/system/

# Reload systemd daemon
sudo systemctl daemon-reload

echo "✓ Service installed!"

echo ""
echo "Step 4: Enabling service to start on boot..."
sudo systemctl enable dadanoradio.service

echo "✓ Service enabled!"

echo ""
echo "Step 5: Starting service..."
sudo systemctl start dadanoradio.service

echo "✓ Service started!"

echo ""
echo "=================================="
echo "Installation Complete!"
echo "=================================="
echo ""
echo "Service Status:"
sudo systemctl status dadanoradio.service --no-pager -l
echo ""
echo "Useful Commands:"
echo "  Check status  : sudo systemctl status dadanoradio.service"
echo "  View logs     : sudo journalctl -u dadanoradio.service -f"
echo "  Stop service  : sudo systemctl stop dadanoradio.service"
echo "  Restart       : sudo systemctl restart dadanoradio.service"
echo "  Disable       : sudo systemctl disable dadanoradio.service"
echo ""
