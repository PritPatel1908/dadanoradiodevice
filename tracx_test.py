#!/usr/bin/env python3
"""
tracx_test.py

Lightweight tester for TracX serial modem.

Features:
- Auto-detect serial ports (or use --port)
- Send basic AT check
- Query network attach (AT+CGATT?) and registration (AT+CREG?)
- Try multiple AT ping command variants and report success/failure

Usage:
  python tracx_test.py --port COM3 --baud 115200 --host 8.8.8.8

Environment:
  TRACX_SERIAL_PORT and TRACX_BAUD are supported as env overrides.

This script requires `pyserial`.
"""

import argparse
import time
import sys
import os
import re

try:
    import serial
    from serial.tools import list_ports
except Exception:
    print("Error: pyserial is required. Install with: pip install pyserial")
    serial = None
    list_ports = None


def list_serial_ports():
    ports = []
    # Prefer pyserial enumeration when available
    if list_ports is not None:
        try:
            for p in list_ports.comports():
                ports.append((p.device, getattr(p, 'description', '')))
        except Exception:
            pass

    # On Linux (Raspberry Pi), also probe common device nodes if pyserial didn't find any
    if not ports and os.name == 'posix':
        try:
            import glob
            candidates = []
            # common USB-serial and CDC ACM
            candidates += glob.glob('/dev/ttyUSB*')
            candidates += glob.glob('/dev/ttyACM*')
            # Raspberry Pi UART
            candidates += glob.glob('/dev/ttyAMA*')
            # symlinked by-id paths (helpful for stable naming)
            candidates += glob.glob('/dev/serial/by-id/*')
            # serial consoles
            candidates += glob.glob('/dev/ttyS*')
            # make unique, preserve order
            seen = set()
            for c in candidates:
                if c not in seen:
                    seen.add(c)
                    ports.append((c, ''))
        except Exception:
            pass

    # On Windows, if nothing found, offer COM1..COM20 probe hints (but don't probe here)
    if not ports and os.name == 'nt':
        try:
            for i in range(1, 21):
                dev = f'COM{i}'
                ports.append((dev, ''))
        except Exception:
            pass

    return ports


def open_serial(port, baud=115200, timeout=1.0):
    try:
        ser = serial.Serial(port, baudrate=baud, timeout=timeout)
        # small pause
        time.sleep(0.1)
        return ser
    except Exception as e:
        print(f"Failed to open {port}: {e}")
        return None


def send_cmd(ser, cmd, wait=1.0, read_until_ok=False):
    """Send AT command and return collected response text."""
    buf = ''
    try:
        if not ser:
            return buf
        if not cmd.endswith('\r') and not cmd.endswith('\n'):
            cmd = cmd + '\r\n'
        ser.reset_input_buffer()
        ser.reset_output_buffer()
        ser.write(cmd.encode())
        # wait for device to respond
        t_end = time.time() + wait
        while time.time() < t_end:
            try:
                n = ser.in_waiting
            except Exception:
                n = 0
            if n:
                data = ser.read(n).decode(errors='ignore')
                buf += data
                # quick break if we see OK/ERROR
                if read_until_ok and ('OK' in buf or 'ERROR' in buf):
                    break
            else:
                time.sleep(0.05)
        # final read
        try:
            n = ser.in_waiting
            if n:
                buf += ser.read(n).decode(errors='ignore')
        except Exception:
            pass
    except Exception as e:
        buf += f"\n<send_cmd error: {e}>"
    return buf


def probe_module(ser, host, timeout=1.0):
    summary = {
        'at_ok': False,
        'cgatt': None,
        'creg': None,
        'ping': None,
        'ping_details': None,
    }

    # Basic AT
    resp = send_cmd(ser, 'AT', wait=0.8, read_until_ok=True)
    if 'OK' in resp:
        summary['at_ok'] = True
        print('AT -> OK')
    else:
        print('AT -> no OK response, got:')
        print(resp)

    # CGATT? (GPRS attach)
    resp = send_cmd(ser, 'AT+CGATT?', wait=0.8, read_until_ok=True)
    summary['cgatt'] = resp.strip()
    print('AT+CGATT? ->')
    print(resp.strip())

    # CREG? (network registration)
    resp = send_cmd(ser, 'AT+CREG?', wait=0.8, read_until_ok=True)
    summary['creg'] = resp.strip()
    print('AT+CREG? ->')
    print(resp.strip())

    # Try a variety of ping commands (different modules use different syntax)
    ping_cmds = [
        f'AT+PING="{host}"',      # common
        f'AT+PING={host}',
        f'AT+QPING="{host}"',     # Quectel style
        f'AT+QPING={host}',
        f'AT#PING={host}',
        f'AT^PING={host}',
        f'AT+PING=1,"{host}"',
    ]

    for cmd in ping_cmds:
        print(f'Trying: {cmd}')
        resp = send_cmd(ser, cmd, wait=3.0, read_until_ok=True)
        resp_clean = resp.strip()
        print(resp_clean)
        # heuristics for success
        if re.search(r'PING.*time=\d+ms', resp, re.IGNORECASE) or 'TTL' in resp_clean or 'bytes from' in resp_clean or 'OK' in resp_clean and ('PING' in resp_clean or 'bytes' in resp_clean):
            summary['ping'] = True
            summary['ping_details'] = resp_clean
            break
        # Some modems return +QPING: 0, or +QPING: 1,<rtt>
        if re.search(r'\+QPING:.*\d', resp_clean) or re.search(r'\+PING:', resp_clean) or re.search(r'\b0\b', resp_clean):
            summary['ping'] = True
            summary['ping_details'] = resp_clean
            break
        # If we see ERROR, try next
        if 'ERROR' in resp_clean:
            continue

    if summary['ping'] is None:
        summary['ping'] = False

    return summary


def main():
    parser = argparse.ArgumentParser(description='TracX serial connectivity tester')
    parser.add_argument('--port', help='Serial port (e.g., COM3 or /dev/ttyUSB0)')
    parser.add_argument('--baud', type=int, default=115200, help='Baud rate (default 115200)')
    parser.add_argument('--host', default=os.environ.get('TRACX_PING_HOST', '8.8.8.8'), help='Host to ping from module')
    parser.add_argument('--timeout', type=float, default=1.0, help='Command timeout seconds')
    parser.add_argument('--interactive', '-i', action='store_true', help='Enter interactive AT mode')
    parser.add_argument('--log', '-l', help='Append interactive session to log file')
    args = parser.parse_args()

    if serial is None:
        print('pyserial not available. Install with: pip install pyserial')
        sys.exit(2)

    port = args.port or os.environ.get('TRACX_SERIAL_PORT')
    baud = args.baud or int(os.environ.get('TRACX_BAUD', '115200'))

    ports = list_serial_ports()
    if not port:
        if not ports:
            print('No serial ports detected. Provide --port or set TRACX_SERIAL_PORT.')
            sys.exit(1)
        print('Detected serial ports:')
        for p, d in ports:
            print(f'  {p} - {d}')
        # choose first
        port = ports[0][0]
        print(f'Auto-selecting {port}')

    ser = open_serial(port, baud=baud, timeout=args.timeout)
    if not ser:
        sys.exit(1)

    try:
        # Interactive AT mode (REPL) if requested
        if args.interactive:
            def interactive_at(ser, log_path=None, timeout=1.0):
                print('Entering interactive AT mode. Type "exit" or Ctrl-D to quit.')
                logf = None
                if log_path:
                    try:
                        logf = open(log_path, 'a', encoding='utf-8')
                    except Exception as e:
                        print(f'Could not open log file {log_path}: {e}')
                        logf = None

                try:
                    while True:
                        try:
                            cmd = input('AT> ')
                        except (EOFError, KeyboardInterrupt):
                            print()  # newline
                            break
                        if not cmd:
                            continue
                        if cmd.strip().lower() in ('exit', 'quit'):
                            break
                        # send and show response
                        resp = send_cmd(ser, cmd, wait=timeout, read_until_ok=True)
                        print(resp.strip())
                        if logf:
                            t = time.strftime('%Y-%m-%d %H:%M:%S')
                            try:
                                logf.write(f'[{t}] > {cmd}\n')
                                logf.write(f'[{t}] < {resp}\n')
                                logf.flush()
                            except Exception:
                                pass
                finally:
                    if logf:
                        try:
                            logf.close()
                        except Exception:
                            pass

            interactive_at(ser, log_path=args.log, timeout=args.timeout)
        else:
            print(f'Probing module on {port} @ {baud}...')
            summary = probe_module(ser, args.host, timeout=args.timeout)
            print('\n=== Summary ===')
            print(f"AT OK: {summary['at_ok']}")
            print(f"CGATT: {summary['cgatt']}")
            print(f"CREG: {summary['creg']}")
            print(f"Ping success: {summary['ping']}")
            if summary['ping_details']:
                print('Ping details:')
                print(summary['ping_details'])
    finally:
        try:
            ser.close()
        except Exception:
            pass


if __name__ == '__main__':
    main()
