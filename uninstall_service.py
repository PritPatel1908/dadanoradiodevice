#!/usr/bin/env python3
import os
import sys
import time
import shutil
import subprocess
from pathlib import Path
import getpass


def run(cmd, check=True):
    print(f"> Running: {' '.join(cmd)}")
    return subprocess.run(cmd, check=check)


def has_systemd():
    return shutil.which('systemctl') is not None and Path('/run/systemd/system').is_dir()


def main():
    script_dir = Path(__file__).resolve().parent
    if os.name == 'nt':
        print("Warning: systemd is not available on Windows. Service operations will be skipped.")

    # Determine sudo usage
    try:
        is_root = (os.geteuid() == 0)
    except AttributeError:
        is_root = False

    SUDO = []
    if not is_root:
        if shutil.which('sudo'):
            # we won't attempt non-interactive sudo detection here
            print('Note: sudo will be used for system operations and may prompt for a password.')
            SUDO = ['sudo']
        else:
            print('No sudo available; please run this script as root to manage system services.')

    print('==================================')
    print('DadaNoRadio Device Service Uninstall')
    print('==================================\n')

    confirm = input('Are you sure you want to uninstall the service? (y/n): ').strip().lower()
    if confirm != 'y':
        print('Uninstallation cancelled.')
        return

    SERVICE_NAME = 'dadanoradio.service'
    UNIT_PATH = f'/etc/systemd/system/{SERVICE_NAME}'

    print('\nStep 1: Stopping service (if running)...')
    if not has_systemd():
        print('- systemd/systemctl not available on this system; skipping service stop.')
    else:
        # Check if unit exists
        try:
            units = subprocess.run(SUDO + ['systemctl', 'list-units', '--type=service', '--all'], capture_output=True, text=True)
            if SERVICE_NAME in units.stdout:
                is_active = subprocess.run(SUDO + ['systemctl', 'is-active', '--quiet', SERVICE_NAME])
                if is_active.returncode == 0:
                    # try polite stop
                    try:
                        run(SUDO + ['systemctl', 'stop', SERVICE_NAME])
                        print('✓ Service stop requested.')
                    except subprocess.CalledProcessError:
                        print('! systemctl stop returned non-zero.')

                    # wait up to 10s
                    for i in range(10):
                        check_active = subprocess.run(SUDO + ['systemctl', 'is-active', '--quiet', SERVICE_NAME])
                        if check_active.returncode != 0:
                            print('✓ Service stopped!')
                            break
                        time.sleep(1)

                    # escalate TERM
                    check_active = subprocess.run(SUDO + ['systemctl', 'is-active', '--quiet', SERVICE_NAME])
                    if check_active.returncode == 0:
                        print('Service did not stop; sending SIGTERM to unit...')
                        subprocess.run(SUDO + ['systemctl', 'kill', '--signal=TERM', SERVICE_NAME])
                        time.sleep(2)

                    check_active = subprocess.run(SUDO + ['systemctl', 'is-active', '--quiet', SERVICE_NAME])
                    if check_active.returncode == 0:
                        print('Service still active; sending SIGKILL to unit...')
                        subprocess.run(SUDO + ['systemctl', 'kill', '--signal=KILL', SERVICE_NAME])
                        time.sleep(1)

                    check_active = subprocess.run(SUDO + ['systemctl', 'is-active', '--quiet', SERVICE_NAME])
                    if check_active.returncode == 0:
                        print(f'! Failed to stop service (still active). Check "sudo journalctl -u {SERVICE_NAME}"')
                else:
                    print('- Service is not active.')
            else:
                print('- Service unit not found (may already be removed).')
        except Exception as e:
            print('Error while checking/stopping service:', e)

    print('\nStep 2: Disabling service...')
    if has_systemd():
        try:
            subprocess.run(SUDO + ['systemctl', 'disable', SERVICE_NAME], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            print('✓ Service disabled (if present).')
        except Exception:
            print('- Service may not be installed or was already disabled.')
    else:
        print('- systemd not present; skipping.')

    print('\nStep 3: Removing service file...')
    if Path(UNIT_PATH).exists():
        try:
            run(SUDO + ['rm', '-f', UNIT_PATH])
            print('✓ Service file removed!')
        except subprocess.CalledProcessError:
            print('! Failed to remove service file (check permissions).')
    else:
        print(f'- No unit file at {UNIT_PATH}')

    print('\nStep 4: Reloading systemd daemon...')
    if has_systemd():
        try:
            run(SUDO + ['systemctl', 'daemon-reload'])
            run(SUDO + ['systemctl', 'reset-failed'])
            print('✓ Systemd reloaded!')
        except subprocess.CalledProcessError:
            print('! Failed to reload systemd.')
    else:
        print('- systemd not present; skipping.')

    print('\n==================================')
    print('Uninstallation Complete!')
    print('==================================\n')
    print('Note: config.json and local database files are preserved.')
    print("To remove all data, manually delete the 'device' folder.")


if __name__ == '__main__':
    main()
