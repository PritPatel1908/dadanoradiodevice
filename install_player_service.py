#!/usr/bin/env python3
import os
import sys
import json
import getpass
import shutil
import subprocess
from pathlib import Path


def prompt_nonempty(prompt):
    while True:
        val = input(prompt).strip()
        if val:
            return val
        print("Error: value cannot be empty.")


def run(cmd, check=True):
    print(f"> Running: {' '.join(cmd)}")
    return subprocess.run(cmd, check=check)


def main():
    script_dir = Path(__file__).resolve().parent

    if os.name == 'nt':
        print("Warning: systemd commands will not work on Windows.\n"
              "This script can still create the config and the .service file,\n"
              "but installing/enabling services requires Linux with systemd.")

    server_url = prompt_nonempty("Enter Server URL (e.g., http://att.easytimeonline.in:9000): ")
    server_url = server_url.rstrip('/')
    device_id = prompt_nonempty("Enter Device ID (e.g., B-0001): ")

    print('\nConfiguration:')
    print('  Server URL:', server_url)
    print('  Device ID :', device_id)
    print('  Install Path:', str(script_dir))
    print('  User:', getpass.getuser())

    confirm = input('Is this correct? (y/n): ').strip().lower()
    if confirm != 'y':
        print('Cancelled.')
        sys.exit(0)

    # Step 1: write config.json
    cfg = {
        'server_url': server_url,
        'device_id': device_id,
    }
    cfg_path = script_dir / 'config.json'
    with cfg_path.open('w', encoding='utf-8') as f:
        json.dump(cfg, f, indent=4)
    print('✓ Config file created at', cfg_path)

    # Determine python path (prefer venv)
    venv_python = script_dir / 'venv' / 'bin' / 'python3'
    if venv_python.exists():
        python_path = str(venv_python)
        print('Using virtual environment Python:', python_path)
    else:
        python3_bin = shutil.which('python3') or shutil.which('python')
        if python3_bin:
            python_path = python3_bin
            print('Using system Python:', python_path)
        else:
            print('Error: python3 not found on PATH.')
            sys.exit(1)

    # Create systemd service file content
    user = getpass.getuser()
    service_text = f'''[Unit]
Description=DadaNoRadio Device Service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
WorkingDirectory={script_dir}
ExecStart={python_path} {script_dir}/main.py --play
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal

Environment="PYTHONUNBUFFERED=1"
ExecStop=/bin/kill -s TERM $MAINPID
KillMode=control-group
KillSignal=TERM
TimeoutStopSec=20

[Install]
WantedBy=multi-user.target
'''

    service_path = script_dir / 'dadanoradio.service'
    service_path.write_text(service_text, encoding='utf-8')
    print('✓ Service file written to', service_path)

    if os.name == 'nt':
        print('\nNote: You are on Windows — service install steps skipped.')
        print('To install the service on Linux, copy the service file to /etc/systemd/system/')
        return

    # Ask before installing systemd service
    do_install = input('\nInstall and enable systemd service now? (requires sudo) (y/n): ').strip().lower()
    if do_install != 'y':
        print('Skipped installing service. You can manually copy', service_path)
        return

    try:
        run(['sudo', 'cp', str(service_path), '/etc/systemd/system/'])
        run(['sudo', 'systemctl', 'daemon-reload'])
        run(['sudo', 'systemctl', 'enable', 'dadanoradio.service'])
        run(['sudo', 'systemctl', 'start', 'dadanoradio.service'])
        print('\n✓ Service installed and started (if systemd available).')
    except subprocess.CalledProcessError as e:
        print('\nError while running command:', e)
        print('You can manually run these commands:')
        print('  sudo cp', service_path, '/etc/systemd/system/')
        print('  sudo systemctl daemon-reload')
        print('  sudo systemctl enable dadanoradio.service')
        print('  sudo systemctl start dadanoradio.service')

    # Show status
    try:
        run(['sudo', 'systemctl', 'status', 'dadanoradio.service', '--no-pager', '-l'], check=False)
    except Exception:
        pass

    print('\nUseful Commands:')
    print('  Check status  : sudo systemctl status dadanoradio.service')
    print('  View logs     : sudo journalctl -u dadanoradio.service -f')
    print('  Stop service  : sudo systemctl stop dadanoradio.service')
    print('  Restart       : sudo systemctl restart dadanoradio.service')
    print('  Disable       : sudo systemctl disable dadanoradio.service')


if __name__ == '__main__':
    main()
