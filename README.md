# DadaNoRadio Device Application

Radio player application for Raspberry Pi that syncs with a central server.

## 🚀 Quick Start (Raspberry Pi)

### Method 1: Automatic Installation (Recommended)

```bash
# 1. Make scripts executable
chmod +x install_service.sh install_dependencies.sh

# 2. Run installation (will automatically check and install dependencies)
./install_service.sh
```

The script will:
- ✅ Check for VLC system libraries
- ✅ Offer to install missing dependencies
- ✅ Ask for Server URL and Device ID
- ✅ Configure and start the service
- ✅ Enable automatic startup on boot

### Method 2: Manual Installation

```bash
# Step 1: Install system dependencies first
sudo ./install_dependencies.sh

# Step 2: Create virtual environment
python3 -m venv venv
source venv/bin/activate

# Step 3: Install Python packages
pip install -r requirements.txt

# Step 4: Run service installation
./install_service.sh
```

## 📦 Dependencies

### System Libraries (installed by install_dependencies.sh):
- VLC media player and libvlc-dev (for live streaming)
- ALSA audio libraries
- Python 3 development headers

### Python Packages (in requirements.txt):
- requests
- schedule
- pygame
- python-vlc

## � Configuration

Install script आपसे पूछेगा:
- **Server URL**: `http://att.easytimeonline.in:9000`
- **Device ID**: `B-0001` (या आपका device ID)

## 🛠️ Useful Commands

```bash
# Service status check
sudo systemctl status dadanoradio.service

# Logs देखें (real-time)
sudo journalctl -u dadanoradio.service -f

# Service restart
sudo systemctl restart dadanoradio.service

# Service stop
sudo systemctl stop dadanoradio.service

# Service uninstall
./uninstall_service.sh
```

## 📖 Detailed Instructions

Complete setup instructions के लिए [SETUP_INSTRUCTIONS.md](SETUP_INSTRUCTIONS.md) देखें।

## 🔧 Manual Usage

बिना service के सीधे चलाने के लिए:

```bash
# Config file से automatically load होगा
python3 main.py --play

# या command line arguments से
python3 main.py --server_url http://att.easytimeonline.in:9000 --device_id B-0001 --play
```

## 📁 Files

- `main.py` - Main application
- `player.py` - Media player logic
- `config.json` - Configuration (auto-created by install script)
- `install_service.sh` - Automatic installation script
- `uninstall_service.sh` - Uninstallation script
- `start.sh` - Manual start script
- `dadanoradio.service` - Systemd service file

---

**Note**: पहली install के बाद सभी settings `config.json` में save हो जाती हैं।
