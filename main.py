import argparse
import requests
import sqlite3
import sys
import os
import threading
import time
import socket
from pathlib import Path
import json
from urllib.parse import urlparse, urljoin
import shutil
import subprocess
import tempfile
# Optional serial support for TracX modem (pyserial)
try:
    import serial
    from serial.tools import list_ports
except Exception:
    serial = None
    list_ports = None

# Constants for file storage
MEDIA_DIR = "media"
SONGS_DIR = os.path.join(MEDIA_DIR, "songs")
ADS_DIR = os.path.join(MEDIA_DIR, "ads")
SYNC_LOCK_FILE = os.path.join(MEDIA_DIR, ".sync.lock")
DB_FILE = 'device.db'
BACKUP_DB_FILE = 'device_backup.db'

def ensure_directories():
    """Ensures that the necessary media directories exist."""
    os.makedirs(SONGS_DIR, exist_ok=True)
    os.makedirs(ADS_DIR, exist_ok=True)

def check_internet(host="8.8.8.8", port=53, timeout=3):
    """
    Checks if the device has internet connectivity by attempting to connect to a public DNS server.
    
    Args:
        host (str): Host to connect to (default: Google DNS).
        port (int): Port to connect to (default: 53).
        timeout (int): Timeout in seconds.
        
    Returns:
        bool: True if connected, False otherwise.
    """
    # First, try to detect connectivity via a serial-connected TracX modem
    def _find_tracx_ports():
        ports = []
        if list_ports is None:
            return ports
        try:
            for p in list_ports.comports():
                ports.append(p.device)
        except Exception:
            pass
        return ports

    def _tracx_check_serial(port_name=None, baud=115200, at_timeout=1.0):
        if serial is None:
            return False
        # Allow disabling TracX probing via env var
        if os.environ.get('TRACX_DISABLE', '').strip() in ('1', 'true', 'yes', 'on'):
            return False
        ports = [port_name] if port_name else _find_tracx_ports()
        if not ports:
            return False
        for p in ports:
            ser = None
            try:
                ser = serial.Serial(p, baudrate=baud, timeout=at_timeout)
                # Basic AT check
                try:
                    ser.reset_input_buffer()
                    ser.reset_output_buffer()
                except Exception:
                    pass
                ser.write(b'AT\r\n')
                time.sleep(0.2)
                resp = ser.read(ser.in_waiting or 64).decode(errors='ignore')
                if 'OK' not in resp:
                    ser.close()
                    continue
                # Check GPRS attach and registration first
                ser.write(b'AT+CGATT?\r\n')
                time.sleep(0.3)
                resp2 = ser.read(ser.in_waiting or 128).decode(errors='ignore')
                attached = False
                if '+CGATT: 1' in resp2 or '\n1\r' in resp2 or '\r\n1\r\n' in resp2:
                    attached = True

                ser.write(b'AT+CREG?\r\n')
                time.sleep(0.3)
                resp3 = ser.read(ser.in_waiting or 128).decode(errors='ignore')
                registered = False
                if ',1' in resp3 or ',5' in resp3:
                    registered = True

                # If neither attached nor registered, this modem likely has no network
                if not (attached or registered):
                    ser.close()
                    continue

                # Try to perform an AT-level ping to confirm data-plane internet
                ping_host = os.environ.get('TRACX_PING_HOST', '8.8.8.8')
                ping_cmds = [
                    f'AT+PING="{ping_host}"',
                    f'AT+PING={ping_host}',
                    f'AT+QPING="{ping_host}"',
                    f'AT+QPING=1,"{ping_host}",4,32,1000',
                    f'AT#PING="{ping_host}"',
                    f'AT^PING={ping_host}',
                    f'AT+PING=1,"{ping_host}"',
                ]

                got_ping = False
                for cmd in ping_cmds:
                    try:
                        # send command
                        tosend = (cmd + '\r\n').encode()
                        ser.reset_input_buffer()
                        ser.reset_output_buffer()
                        ser.write(tosend)
                        # wait a bit longer for ping replies
                        time.sleep(1.0)
                        out = ser.read(ser.in_waiting or 512).decode(errors='ignore')
                        out_clean = out.strip()
                        if not out_clean:
                            # give a bit more time
                            time.sleep(1.0)
                            out = ser.read(ser.in_waiting or 512).decode(errors='ignore')
                            out_clean = out.strip()

                        # Heuristics for success
                        if ('time=' in out) or ('bytes from' in out) or ('TTL' in out) or ('+QPING:' in out) or ('+PING:' in out):
                            got_ping = True
                            break
                        # Some modems return OK after ping sequence
                        if 'OK' in out and ('PING' in cmd or 'QPING' in cmd):
                            got_ping = True
                            break
                        # If explicit error, try next command
                        if 'ERROR' in out or '+CME ERROR' in out:
                            continue
                    except Exception:
                        continue

                try:
                    ser.close()
                except Exception:
                    pass

                if got_ping:
                    return True
            except Exception:
                try:
                    if ser:
                        ser.close()
                except Exception:
                    pass
                continue
        return False

    # Prefer explicit environment config if provided
    tracx_port = os.environ.get('TRACX_SERIAL_PORT')
    try:
        tracx_baud = int(os.environ.get('TRACX_BAUD', '115200'))
    except Exception:
        tracx_baud = 115200

    try:
        # Only attempt TracX serial probing when explicitly requested.
        # Avoid probing on Windows hosts or when pyserial is present but no hardware is attached.
        tracx_force = os.environ.get('TRACX_FORCE', '').strip().lower() in ('1', 'true', 'yes', 'on')
        if (tracx_port or tracx_force) and not sys.platform.startswith('win') and serial is not None:
            if _tracx_check_serial(port_name=tracx_port, baud=tracx_baud, at_timeout=1.0):
                print("Internet connectivity detected via TracX serial modem.")
                return True
    except Exception:
        # If serial probing fails, fall back to socket-based check
        pass

    # Fallback: socket-based check (UDP/TCP to public DNS)
    try:
        socket.setdefaulttimeout(timeout)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.connect((host, port))
        s.close()
        print("Internet connectivity detected via socket.")
        return True
    except socket.error:
        print("No internet connectivity detected.")
        return False

def init_db(server_url, device_id):
    """
    Initializes the local SQLite database and stores the authentication details.
    Creates tables for auth, schedule, songs, and ads.
    
    Args:
        server_url (str): The URL of the server.
        device_id (str): The unique ID of the device.
    """
    try:
        # DB file name
        db_file = DB_FILE
        
        # Connect to SQLite database (creates it if it doesn't exist)
        conn = sqlite3.connect(db_file)
        cursor = conn.cursor()
        
        # 1. Create auth table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS auth (
                server_url TEXT,
                device_id TEXT
            )
        ''')
        
        # 2. Create schedule table
        # Stores the current schedule configuration
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS schedule (
                schedule_id INTEGER,
                ad_interval INTEGER,
                ads_override_to_song INTEGER DEFAULT 1,
                live_stream_url TEXT,
                is_live INTEGER DEFAULT 0,
                start_date TEXT,
                end_date TEXT,
                exception_dates TEXT, -- Stored as JSON list
                time_slots TEXT,      -- Stored as JSON list
                live_start_time TEXT,
                live_end_time TEXT,
                UNIQUE(schedule_id)
            )
        ''')

        # Migration: Check if live_stream_url exists, if not add it
        cursor.execute("PRAGMA table_info(schedule)")
        columns = [info[1] for info in cursor.fetchall()]
        if 'live_stream_url' not in columns:
            cursor.execute("ALTER TABLE schedule ADD COLUMN live_stream_url TEXT")
            print("Migrated DB: Added live_stream_url to schedule table.")
        
        # Migration: Check if is_live exists, if not add it
        if 'is_live' not in columns:
            cursor.execute("ALTER TABLE schedule ADD COLUMN is_live INTEGER DEFAULT 0")
            print("Migrated DB: Added is_live to schedule table.")

        # Migration: Add new schedule fields
        if 'start_date' not in columns:
            cursor.execute("ALTER TABLE schedule ADD COLUMN start_date TEXT")
            print("Migrated DB: Added start_date to schedule table.")
        if 'end_date' not in columns:
            cursor.execute("ALTER TABLE schedule ADD COLUMN end_date TEXT")
            print("Migrated DB: Added end_date to schedule table.")
        if 'exception_dates' not in columns:
            cursor.execute("ALTER TABLE schedule ADD COLUMN exception_dates TEXT")
            print("Migrated DB: Added exception_dates to schedule table.")
        if 'time_slots' not in columns:
            cursor.execute("ALTER TABLE schedule ADD COLUMN time_slots TEXT")
            print("Migrated DB: Added time_slots to schedule table.")
        if 'live_start_time' not in columns:
            cursor.execute("ALTER TABLE schedule ADD COLUMN live_start_time TEXT")
            print("Migrated DB: Added live_start_time to schedule table.")
        if 'live_end_time' not in columns:
            cursor.execute("ALTER TABLE schedule ADD COLUMN live_end_time TEXT")
            print("Migrated DB: Added live_end_time to schedule table.")
        if 'next_location' not in columns:
            try:
                cursor.execute("ALTER TABLE schedule ADD COLUMN next_location TEXT")
                print("Migrated DB: Added next_location to schedule table.")
            except Exception:
                pass
        if 'announce_station_name' not in columns:
            try:
                cursor.execute("ALTER TABLE schedule ADD COLUMN announce_station_name INTEGER DEFAULT 0")
                print("Migrated DB: Added announce_station_name to schedule table.")
            except Exception:
                pass
        if 'station_name_play_after_second' not in columns:
            try:
                cursor.execute("ALTER TABLE schedule ADD COLUMN station_name_play_after_second INTEGER DEFAULT 0")
                print("Migrated DB: Added station_name_play_after_second to schedule table.")
            except Exception:
                pass

        # Migration: add settings JSON column and per-layer volume columns if missing
        try:
            cursor.execute("PRAGMA table_info(schedule)")
            schedule_columns = [info[1] for info in cursor.fetchall()]
        except Exception:
            schedule_columns = []

        if 'settings' not in schedule_columns:
            try:
                cursor.execute("ALTER TABLE schedule ADD COLUMN settings TEXT")
                print("Migrated DB: Added settings to schedule table.")
            except Exception:
                pass
        if 'song_volume_db' not in schedule_columns:
            try:
                cursor.execute("ALTER TABLE schedule ADD COLUMN song_volume_db REAL DEFAULT 0.0")
                print("Migrated DB: Added song_volume_db to schedule table.")
            except Exception:
                pass
        if 'ad_volume_db' not in schedule_columns:
            try:
                cursor.execute("ALTER TABLE schedule ADD COLUMN ad_volume_db REAL DEFAULT 0.0")
                print("Migrated DB: Added ad_volume_db to schedule table.")
            except Exception:
                pass
        if 'announcement_volume_db' not in schedule_columns:
            try:
                cursor.execute("ALTER TABLE schedule ADD COLUMN announcement_volume_db REAL DEFAULT 0.0")
                print("Migrated DB: Added announcement_volume_db to schedule table.")
            except Exception:
                pass
        # Accept typo 'streem_volume_db' for compatibility
        if 'streem_volume_db' not in schedule_columns and 'stream_volume_db' not in schedule_columns:
            try:
                cursor.execute("ALTER TABLE schedule ADD COLUMN streem_volume_db REAL DEFAULT 0.0")
                print("Migrated DB: Added streem_volume_db to schedule table.")
            except Exception:
                pass

        # 3. Create songs table
        # Stores downloaded songs metadata
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS songs (
                id INTEGER, 
                track_id TEXT UNIQUE,
                song_name TEXT,
                position INTEGER,
                store_path TEXT
            )
        ''')

        # 3b. Create playlist table to preserve schedule order and duplicates
        # This table stores the playback order (position) and allows the same
        # `track_id` to appear multiple times in the schedule without duplicating
        # file downloads.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS playlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                track_id TEXT,
                position INTEGER
            )
        ''')

        # 4. Create ads table
        # Stores downloaded ads metadata
        # Note: track_id is NOT unique - same ad can be scheduled multiple times
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS ads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                track_id TEXT,
                ad_name TEXT,
                position INTEGER,
                slot_index INTEGER,
                play_before_song_index INTEGER,
                city_name TEXT,
                store_path TEXT,
                priority INTEGER,
                next_ad_interval INTEGER  -- Stores the interval after which the next ad should play
            )
        ''')
        
        # 5. Create ad_logs table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS ad_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ad_track_id TEXT,
                schedule_id INTEGER,
                play_datetime TEXT,
                position INTEGER, -- Queue position or slot
                synced INTEGER DEFAULT 0,
                is_played INTEGER DEFAULT 0
            )
        ''')

        # Migration: add is_played column to ad_logs if missing
        cursor.execute("PRAGMA table_info(ad_logs)")
        ad_logs_columns = [info[1] for info in cursor.fetchall()]
        if 'is_played' not in ad_logs_columns:
            try:
                cursor.execute("ALTER TABLE ad_logs ADD COLUMN is_played INTEGER DEFAULT 0")
                print("Migrated DB: Added is_played to ad_logs table.")
            except Exception:
                pass

        # 6. Create song_logs table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS song_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                song_track_id TEXT,
                schedule_id INTEGER,
                play_datetime TEXT,
                duration_played REAL,
                total_duration REAL,
                is_complete INTEGER DEFAULT 0
            )
        ''')
        
        # Migration: Check if next_ad_interval exists in ads table, if not add it
        cursor.execute("PRAGMA table_info(ads)")
        ads_columns = [info[1] for info in cursor.fetchall()]
        if 'next_ad_interval' not in ads_columns:
            cursor.execute("ALTER TABLE ads ADD COLUMN next_ad_interval INTEGER")
            print("Migrated DB: Added next_ad_interval to ads table.")
        # Migration: add play_before_song_index column
        if 'play_before_song_index' not in ads_columns:
            try:
                cursor.execute("ALTER TABLE ads ADD COLUMN play_before_song_index INTEGER")
                print("Migrated DB: Added play_before_song_index to ads table.")
            except Exception:
                pass
        # Migration: add ads_override_to_song to schedule if missing
        cursor.execute("PRAGMA table_info(schedule)")
        schedule_columns = [info[1] for info in cursor.fetchall()]
        if 'ads_override_to_song' not in schedule_columns:
            try:
                cursor.execute("ALTER TABLE schedule ADD COLUMN ads_override_to_song INTEGER DEFAULT 1")
                print("Migrated DB: Added ads_override_to_song to schedule table.")
            except Exception:
                pass
        
        # Migration: Remove UNIQUE constraint from ads.track_id to allow same ad at multiple positions
        # Check if the constraint exists by trying to insert a duplicate
        try:
            cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='ads'")
            schema = cursor.fetchone()
            if schema and 'UNIQUE' in schema[0] and 'track_id' in schema[0]:
                print("Migrating ads table to remove UNIQUE constraint on track_id...")
                # Create new ads table without UNIQUE constraint
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS ads_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        track_id TEXT,
                        ad_name TEXT,
                        position INTEGER,
                        slot_index INTEGER,
                        play_before_song_index INTEGER,
                        city_name TEXT,
                        store_path TEXT,
                        priority INTEGER,
                        next_ad_interval INTEGER
                    )
                ''')
                # Copy data from old table (keep only unique track_id entries to avoid initial duplicates)
                cursor.execute('''
                    INSERT INTO ads_new (track_id, ad_name, position, slot_index, play_before_song_index, city_name, store_path, priority, next_ad_interval)
                    SELECT track_id, ad_name, position, slot_index, play_before_song_index, city_name, store_path, priority, next_ad_interval
                    FROM ads
                ''')
                # Drop old table
                cursor.execute('DROP TABLE ads')
                # Rename new table
                cursor.execute('ALTER TABLE ads_new RENAME TO ads')
                conn.commit()
                print("Migrated DB: Removed UNIQUE constraint from ads.track_id")
        except Exception as e:
            print(f"Note: ads table migration check: {e}")
        
        # Check if auth data already exists to decide whether to update or insert
        cursor.execute('SELECT count(*) FROM auth')
        count = cursor.fetchone()[0]
        
        if count > 0:
            # Update existing record
            cursor.execute('UPDATE auth SET server_url = ?, device_id = ?', (server_url, device_id))
            print("Updated existing authentication configuration.")
        else:
            # Insert new record
            cursor.execute('INSERT INTO auth (server_url, device_id) VALUES (?, ?)', (server_url, device_id))
            print("Stored new authentication configuration.")
            
        # Commit changes and close connection
        conn.commit()
        conn.close()
        print("Database initialized successfully.")
        try:
            maintain_db_backup(silent=True)
        except Exception:
            pass
        
    except sqlite3.Error as e:
        print(f"Database error during initialization: {e}")
        sys.exit(1)

def get_auth_config():
    """Retrieves server_url and device_id from the local database."""
    try:
        conn = sqlite3.connect(DB_FILE)
        cursor = conn.cursor()
        cursor.execute('SELECT server_url, device_id FROM auth LIMIT 1')
        row = cursor.fetchone()
        conn.close()
        if row:
            return row[0], row[1]
        return None, None
    except sqlite3.Error:
        return None, None


def _db_has_required_tables(db_file='device.db'):
    """Check whether the local DB exists and has the minimum required tables."""
    if not os.path.exists(db_file):
        return False

    required = {
        'auth',
        'schedule',
        'songs',
        'playlist',
        'ads',
        'ad_logs',
        'song_logs',
    }

    try:
        conn = sqlite3.connect(db_file)
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
        existing = {row[0] for row in cursor.fetchall()}
        conn.close()
        return required.issubset(existing)
    except sqlite3.Error:
        return False


def ensure_db_ready(server_url=None, device_id=None, silent=False):
    """Ensure DB schema and auth record exist, recreating DB when needed."""
    if _db_has_required_tables(DB_FILE):
        return True

    # Prefer fast restore from backup before doing a full re-init.
    if restore_db_from_backup(silent=silent):
        return True

    # Fall back to config file if credentials are not currently available.
    if not server_url or not device_id:
        cfg_url, cfg_id = load_config()
        server_url = server_url or cfg_url
        device_id = device_id or cfg_id

    if not server_url or not device_id:
        if not silent:
            print("Cannot recreate database: missing server_url/device_id.")
        return False

    if not silent:
        print("Database missing/incomplete. Re-initializing local DB...")

    init_db(server_url.rstrip('/'), device_id)
    return _db_has_required_tables(DB_FILE)


def restore_db_from_backup(silent=False):
    """Restore main DB from backup DB when backup is valid."""
    if not _db_has_required_tables(BACKUP_DB_FILE):
        return False

    tmp_file = DB_FILE + '.restore.tmp'
    src = None
    dst = None
    try:
        src = sqlite3.connect(BACKUP_DB_FILE)
        dst = sqlite3.connect(tmp_file)
        src.backup(dst)
        dst.close()
        dst = None
        src.close()
        src = None

        os.replace(tmp_file, DB_FILE)
        if not silent:
            print("Restored main DB from backup DB.")
        return _db_has_required_tables(DB_FILE)
    except Exception as e:
        if not silent:
            print(f"Failed restoring DB from backup: {e}")
        return False
    finally:
        try:
            if src:
                src.close()
        except Exception:
            pass
        try:
            if dst:
                dst.close()
        except Exception:
            pass
        try:
            if os.path.exists(tmp_file):
                os.remove(tmp_file)
        except Exception:
            pass


def maintain_db_backup(silent=True):
    """Keep backup DB in sync with main DB using SQLite online backup API."""
    if not _db_has_required_tables(DB_FILE):
        return False

    tmp_file = BACKUP_DB_FILE + '.tmp'
    src = None
    dst = None
    try:
        src = sqlite3.connect(DB_FILE)
        dst = sqlite3.connect(tmp_file)
        src.backup(dst)
        dst.close()
        dst = None
        src.close()
        src = None

        os.replace(tmp_file, BACKUP_DB_FILE)
        return True
    except Exception as e:
        if not silent:
            print(f"Failed to update DB backup: {e}")
        return False
    finally:
        try:
            if src:
                src.close()
        except Exception:
            pass
        try:
            if dst:
                dst.close()
        except Exception:
            pass
        try:
            if os.path.exists(tmp_file):
                os.remove(tmp_file)
        except Exception:
            pass


def _is_pid_running(pid):
    """Return True when process id appears to be alive on current platform."""
    try:
        pid = int(pid)
    except Exception:
        return False

    if pid <= 0:
        return False

    # Cross-platform best effort: os.kill(pid, 0) works on Linux/Unix and is
    # commonly available on Windows Python as well.
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
    except Exception:
        return False


def acquire_sync_lock(lock_file=SYNC_LOCK_FILE, silent=False, stale_after_seconds=900):
    """Acquire sync lock, auto-clearing stale lock files when safe."""
    try:
        fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            os.write(fd, str(os.getpid()).encode())
        finally:
            os.close(fd)
        return True
    except FileExistsError:
        pass
    except Exception as e:
        if not silent:
            print(f"Could not create sync lock (continuing without lock): {e}")
        return True

    # Lock file exists: decide if it is stale.
    lock_pid = None
    lock_age = None
    try:
        with open(lock_file, 'r', encoding='utf-8', errors='ignore') as f:
            content = (f.read() or '').strip()
            lock_pid = int(content) if content else None
    except Exception:
        lock_pid = None

    try:
        lock_age = max(0, time.time() - os.path.getmtime(lock_file))
    except Exception:
        lock_age = None

    pid_is_running = _is_pid_running(lock_pid) if lock_pid else False
    should_clear = False

    # Clear when PID is missing/dead, or lock is very old.
    if lock_pid is None or not pid_is_running:
        should_clear = True
    elif lock_age is not None and lock_age > stale_after_seconds:
        should_clear = True

    if should_clear:
        try:
            os.remove(lock_file)
            if not silent:
                if lock_pid:
                    print(f"Removed stale sync lock (pid={lock_pid}, age={int(lock_age or 0)}s).")
                else:
                    print("Removed stale sync lock (no valid pid).")
        except Exception as e:
            if not silent:
                print(f"Sync lock exists but could not be removed: {e}")
            return False

        # Retry acquire once after cleanup.
        try:
            fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, str(os.getpid()).encode())
            finally:
                os.close(fd)
            return True
        except FileExistsError:
            return False
        except Exception as e:
            if not silent:
                print(f"Could not create sync lock after cleanup: {e}")
            return False

    return False


def _load_config(path='device_config.json'):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception:
        return {}


def _save_config(cfg, path='device_config.json'):
    tmp = path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        try:
            os.replace(tmp, path)
        except Exception:
            os.rename(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def update_config_from_sync(resp, path='device_config.json'):
    """
    Update local config file from sync API response.

        - Saves `next_location` (top-level), `pre_fix_announcement`, and
            `post_fix_announcement` (from response settings).
    - Only writes the file when values differ from already-saved ones.

    Returns: (updated: bool, changes: dict)
    """
    if not isinstance(resp, dict):
        return False, {}

    cfg = _load_config(path)
    changes = {}

    next_loc = resp.get('next_location')
    # If the response explicitly contains the `next_location` key (even if null),
    # treat that as an instruction to update the saved config so the local file
    # reflects the server intent. This allows clearing the value when server
    # sends null.
    if 'next_location' in resp and cfg.get('next_location') != next_loc:
        cfg['next_location'] = next_loc
        changes['next_location'] = next_loc

    settings = resp.get('settings')
    if settings is None:
        settings = (resp.get('schedule') or {}).get('settings')
    if settings is None:
        settings = {}

    # Update pre/post announcement keys when explicitly present in response.
    # This also supports clearing values when API sends null.
    if 'pre_fix_announcement' in settings:
        pre_fix = settings.get('pre_fix_announcement')
        if cfg.get('pre_fix_announcement') != pre_fix:
            cfg['pre_fix_announcement'] = pre_fix
            changes['pre_fix_announcement'] = pre_fix

    if 'post_fix_announcement' in settings:
        post_fix = settings.get('post_fix_announcement')
        if cfg.get('post_fix_announcement') != post_fix:
            cfg['post_fix_announcement'] = post_fix
            changes['post_fix_announcement'] = post_fix

    if changes:
        _save_config(cfg, path)
        try:
            print("Config updated keys:", ", ".join(changes.keys()))
        except Exception:
            pass
        return True, changes

    try:
        print("No config changes needed.")
    except Exception:
        pass
    return False, {}

def download_file(url, save_path, silent=False):
    """
    Downloads a file from a URL to a specific path.
    
    Args:
        url (str): The download URL.
        save_path (str): The local path to save the file.
        silent (bool): If True, suppresses output.
        
    Returns:
        bool: True if successful, False otherwise.
    """
    # Download with retries, write to temp file, and validate content to avoid
    # saving HTML error pages or truncated files that break decoders.
    # Use a per-download temporary filename to avoid collisions when multiple
    # syncs/downloads run concurrently. Keep the temp file in same directory
    # so os.replace stays atomic on the same filesystem.
    tmp_dir = os.path.dirname(save_path) or '.'
    tmp_path = save_path + f".part.{os.getpid()}.{int(time.time()*1000)}"
    attempts = 3
    for attempt in range(1, attempts + 1):
        try:
            if not silent:
                print(f"Downloading {url} to {save_path} (attempt {attempt})...")

            # Download via HTTP streaming into a temporary file first. After a
            # single download we will run validation and (if necessary) a
            # transcode locally. This avoids making multiple HTTP requests to
            # the server for the same resource.
            with requests.get(url, stream=True, timeout=15) as r:
                r.raise_for_status()
                content_type = r.headers.get('Content-Type', '')
                with open(tmp_path, 'wb') as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)

            # Basic validation: file size
            try:
                size = os.path.getsize(tmp_path)
            except OSError:
                size = 0

            if size < 2048:
                # Too small to be a valid audio file; discard and retry
                if not silent:
                    print(f"Downloaded file too small ({size} bytes); discarding.")
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
                continue

            # If content-type doesn't look like audio, attempt a light validation
            valid_audio = True
            if 'audio' not in content_type.lower():
                valid_audio = False

            # Try Mutagen to validate MP3 (if available); this catches mislabeled files
            if not valid_audio:
                try:
                    from mutagen.mp3 import MP3
                    audio = MP3(tmp_path)
                    if audio and hasattr(audio.info, 'length') and audio.info.length > 0:
                        valid_audio = True
                except Exception:
                    valid_audio = False

            # If still invalid, try probing with ffprobe (if installed)
            if not valid_audio:
                try:
                    ffprobe = shutil.which('ffprobe')
                    if ffprobe:
                        cmd = [ffprobe, '-v', 'error', '-show_entries', 'stream=codec_type', '-of', 'default=noprint_wrappers=1', tmp_path]
                        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
                        out = p.stdout + p.stderr
                        if 'codec_type=audio' in out:
                            valid_audio = True
                except Exception:
                    valid_audio = False

            # If invalid audio, try to transcode to MP3 using ffmpeg (if available)
            if not valid_audio:
                try:
                    ffmpeg = shutil.which('ffmpeg')
                    if ffmpeg:
                        # Attempt a quick transcode into final path
                        transcode_tmp = save_path + '.transcode.mp3'
                        cmd = [ffmpeg, '-y', '-i', tmp_path, '-vn', '-ar', '44100', '-ac', '2', '-b:a', '128k', transcode_tmp]
                        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
                        if os.path.exists(transcode_tmp) and os.path.getsize(transcode_tmp) > 2048:
                            # Replace tmp_path with transcoded file
                            try:
                                os.replace(transcode_tmp, tmp_path)
                                valid_audio = True
                            except Exception:
                                try:
                                    os.rename(transcode_tmp, tmp_path)
                                    valid_audio = True
                                except Exception:
                                    valid_audio = False
                        else:
                            # cleanup
                            try:
                                if os.path.exists(transcode_tmp):
                                    os.remove(transcode_tmp)
                            except Exception:
                                pass
                except Exception:
                    valid_audio = False

            if not valid_audio:
                if not silent:
                    print(f"Warning: downloaded content is not recognized as audio (Content-Type: {content_type}). Discarding.")
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
                continue

            # Only transcode when necessary: probe file codec and skip if already MP3.
            try:
                ffmpeg = shutil.which('ffmpeg')
                ffprobe = shutil.which('ffprobe')
                should_transcode = True

                # If we can probe the file and it's already MP3, do a lightweight
                # decode-check with ffmpeg to catch malformed frames. If the
                # decode-check passes, skip transcode (fast path). If it fails,
                # force a transcode to produce a clean MP3 compatible with
                # decoders like libmpg123 on ARM.
                if ffprobe:
                    try:
                        pcmd = [ffprobe, '-v', 'error', '-select_streams', 'a:0', '-show_entries', 'stream=codec_name', '-of', 'default=noprint_wrappers=1:nokey=1', tmp_path]
                        p = subprocess.run(pcmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
                        codec = p.stdout.strip().lower()
                        if codec and 'mp3' in codec:
                            # If ffmpeg is available, run a quick decode test to
                            # ensure there are no hidden frame errors that some
                            # decoders (like mpg123 on ARM) choke on.
                            if ffmpeg:
                                try:
                                    fcmd = [ffmpeg, '-v', 'error', '-i', tmp_path, '-f', 'null', '-']
                                    p2 = subprocess.run(fcmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=8)
                                    # If ffmpeg reports errors (non-zero or stderr), mark for transcode
                                    if p2.returncode != 0 or (p2.stderr and p2.stderr.strip()):
                                        should_transcode = True
                                        if not silent:
                                            print("  → MP3 detected but decode-check failed; will transcode to clean MP3.")
                                    else:
                                        should_transcode = False
                                        if not silent:
                                            print("  → Source is already MP3 and passes decode check; skipping transcode (fast path).")
                                except Exception:
                                    # If decode-check fails unexpectedly, fall back to transcode
                                    should_transcode = True
                            else:
                                # No ffmpeg available to validate; rely on codec probe
                                should_transcode = False
                                if not silent:
                                    print("  → Source is already MP3; skipping transcode (fast path).")
                    except Exception:
                        # If probing fails, fall back to transcode decision based on valid_audio flag
                        should_transcode = not valid_audio

                # If ffmpeg available and we determined we need to transcode, do it.
                if ffmpeg and should_transcode:
                    if not silent:
                        print(f"  → Transcoding to clean MP3 format...")
                    transcode_tmp = tmp_path + '.clean.mp3'
                    # Encode to a reasonable bitrate; keep timeout modest to avoid long waits
                    tcmd = [
                        ffmpeg, '-y', '-i', tmp_path,
                        '-vn',  # No video
                        '-ar', '44100',  # Sample rate
                        '-ac', '2',  # Stereo
                        '-b:a', '128k',  # Bitrate (faster than 192k)
                        '-acodec', 'libmp3lame',
                        '-write_xing', '0',
                        transcode_tmp
                    ]
                    result = subprocess.run(tcmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
                    if result.returncode == 0 and os.path.exists(transcode_tmp) and os.path.getsize(transcode_tmp) > 2048:
                        try:
                            os.replace(transcode_tmp, tmp_path)
                            if not silent:
                                print(f"  ✓ Transcoded successfully")
                        except Exception:
                            try:
                                os.rename(transcode_tmp, tmp_path)
                            except Exception:
                                if not silent:
                                    print(f"  ⚠ Warning: Could not replace with transcoded file")
                    else:
                        if not silent:
                            print(f"  ⚠ Warning: Transcoding failed or produced invalid output; using original file")
                        try:
                            if os.path.exists(transcode_tmp):
                                os.remove(transcode_tmp)
                        except Exception:
                            pass
                else:
                    # No ffmpeg or decided not to transcode
                    if not ffmpeg and not silent:
                        print("  → ffmpeg not found; skipping optional transcode.")
            except Exception as ex:
                if not silent:
                    print(f"  ⚠ Transcoding step unavailable: {ex}")

            # All checks passed, move into final path
            try:
                os.replace(tmp_path, save_path)
            except Exception:
                # Fallback to rename
                try:
                    os.rename(tmp_path, save_path)
                except Exception:
                    pass

            if not silent:
                print(f"Download complete: {save_path}")
            return True

        except requests.exceptions.RequestException as e:
            if not silent:
                print(f"Download attempt {attempt} failed: {e}")
            # Cleanup temp file before retrying
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            # If last attempt, return False
            if attempt == attempts:
                if not silent:
                    print(f"Failed to download {url}: {e}")
                return False
            # otherwise retry
            time.sleep(1)
        except Exception as e:
            if not silent:
                print(f"Unexpected error downloading {url}: {e}")
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            return False


def normalize_download_url(url, server_url):
    """Normalize download URL: handle relative URLs or URLs pointing to localhost.

    If `url` is relative or points to localhost/127.0.0.1, rewrite it to use
    the provided `server_url` base.
    """
    if not url:
        return url
    if not server_url:
        return url
    try:
        parsed = urlparse(url)
        # Relative URL (no scheme)
        if not parsed.scheme:
            return urljoin(server_url.rstrip('/') + '/', url.lstrip('/'))

        hostname = parsed.hostname
        if hostname in (None, 'localhost', '127.0.0.1'):
            path = parsed.path or ''
            if parsed.query:
                path = path + '?' + parsed.query
            return urljoin(server_url.rstrip('/') + '/', path.lstrip('/'))

        return url
    except Exception:
        return url

def validate_media_files(silent=False):
    """
    Validates all downloaded media files and removes corrupt/invalid ones.
    Uses ffprobe to check if files are valid audio.
    
    Args:
        silent (bool): If True, suppresses output.
    """
    conn = None
    try:
        conn = sqlite3.connect('device.db')
        cursor = conn.cursor()
        
        # Check songs
        cursor.execute("SELECT track_id, store_path FROM songs")
        songs = cursor.fetchall()
        
        for track_id, path in songs:
            if not os.path.exists(path):
                if not silent:
                    print(f"Song file missing, removing from DB: {path}")
                cursor.execute("DELETE FROM songs WHERE track_id = ?", (track_id,))
                continue
            
            # Check if file is valid audio using ffprobe
            is_valid = False
            needs_transcode = False
            try:
                ffprobe = shutil.which('ffprobe')
                if ffprobe:
                    cmd = [ffprobe, '-v', 'error', '-select_streams', 'a:0', '-show_entries', 'stream=codec_name', '-of', 'default=noprint_wrappers=1:nokey=1', path]
                    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
                    codec = p.stdout.strip()
                    if codec and len(codec) > 0:
                        is_valid = True
                        # Check if it's NOT mp3, mark for transcode
                        if 'mp3' not in codec.lower():
                            needs_transcode = True
                else:
                    # Fallback: check file size
                    size = os.path.getsize(path)
                    if size > 10000:  # At least 10KB
                        is_valid = True
            except Exception:
                is_valid = False
            
            # If file needs transcoding to clean MP3, do it now
            if is_valid and needs_transcode:
                try:
                    ffmpeg = shutil.which('ffmpeg')
                    if ffmpeg:
                        if not silent:
                            print(f"Transcoding song to clean MP3: {path}")
                        transcode_tmp = path + '.clean.mp3'
                        tcmd = [
                            ffmpeg, '-y', '-i', path,
                            '-vn', '-ar', '44100', '-ac', '2', '-b:a', '192k',
                            '-acodec', 'libmp3lame', '-write_xing', '0',
                            transcode_tmp
                        ]
                        result = subprocess.run(tcmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
                        if result.returncode == 0 and os.path.exists(transcode_tmp) and os.path.getsize(transcode_tmp) > 2048:
                            try:
                                os.replace(transcode_tmp, path)
                                if not silent:
                                    print(f"  ✓ Song transcoded successfully")
                            except Exception:
                                try:
                                    os.rename(transcode_tmp, path)
                                except Exception:
                                    is_valid = False
                        else:
                            is_valid = False
                except Exception:
                    is_valid = False
            
            if not is_valid:
                if not silent:
                    print(f"Invalid/corrupt song detected, removing: {path}")
                try:
                    os.remove(path)
                except OSError:
                    pass
                cursor.execute("DELETE FROM songs WHERE track_id = ?", (track_id,))
        
        # Check ads
        cursor.execute("SELECT track_id, store_path FROM ads")
        ads = cursor.fetchall()
        
        for track_id, path in ads:
            if not os.path.exists(path):
                if not silent:
                    print(f"Ad file missing, removing from DB: {path}")
                cursor.execute("DELETE FROM ads WHERE track_id = ?", (track_id,))
                continue
            
            # Check if file is valid audio
            is_valid = False
            needs_transcode = False
            try:
                ffprobe = shutil.which('ffprobe')
                if ffprobe:
                    cmd = [ffprobe, '-v', 'error', '-select_streams', 'a:0', '-show_entries', 'stream=codec_name', '-of', 'default=noprint_wrappers=1:nokey=1', path]
                    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
                    codec = p.stdout.strip()
                    if codec and len(codec) > 0:
                        is_valid = True
                        if 'mp3' not in codec.lower():
                            needs_transcode = True
                else:
                    size = os.path.getsize(path)
                    if size > 5000:
                        is_valid = True
            except Exception:
                is_valid = False
            
            # Transcode ad if needed
            if is_valid and needs_transcode:
                try:
                    ffmpeg = shutil.which('ffmpeg')
                    if ffmpeg:
                        if not silent:
                            print(f"Transcoding ad to clean MP3: {path}")
                        transcode_tmp = path + '.clean.mp3'
                        tcmd = [
                            ffmpeg, '-y', '-i', path,
                            '-vn', '-ar', '44100', '-ac', '2', '-b:a', '128k',
                            '-acodec', 'libmp3lame', '-write_xing', '0',
                            transcode_tmp
                        ]
                        result = subprocess.run(tcmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
                        if result.returncode == 0 and os.path.exists(transcode_tmp) and os.path.getsize(transcode_tmp) > 2048:
                            try:
                                os.replace(transcode_tmp, path)
                                if not silent:
                                    print(f"  ✓ Ad transcoded successfully")
                            except Exception:
                                try:
                                    os.rename(transcode_tmp, path)
                                except Exception:
                                    is_valid = False
                        else:
                            is_valid = False
                except Exception:
                    is_valid = False
            
            if not is_valid:
                if not silent:
                    print(f"Invalid/corrupt ad detected, removing: {path}")
                try:
                    os.remove(path)
                except OSError:
                    pass
                cursor.execute("DELETE FROM ads WHERE track_id = ?", (track_id,))
        
        conn.commit()
        if not silent:
            print("Media validation complete.")
            
    except Exception as e:
        if not silent:
            print(f"Error during media validation: {e}")
    finally:
        if conn:
            conn.close()


def sync_device(server_url=None, device_id=None, silent=False):
    """
    Synchronizes the device with the server.
    Fetches schedule, songs, and ads. Updates DB and downloads/deletes files.
    
    Args:
        server_url (str): Server URL.
        device_id (str): Device ID.
        silent (bool): If True, suppresses non-error output.
    """
    # If not provided, fetch from DB
    if not server_url or not device_id:
        stored_url, stored_id = get_auth_config()
        server_url = server_url or stored_url
        device_id = device_id or stored_id

    # If auth is not in DB (for example DB was deleted), fall back to config file.
    if not server_url or not device_id:
        cfg_url, cfg_id = load_config()
        server_url = server_url or cfg_url
        device_id = device_id or cfg_id

    if not server_url or not device_id:
        if not silent:
            print("Error: Missing server_url or device_id. Authentication needed.")
        return

    # Self-heal DB when `device.db` was deleted or schema is incomplete.
    if not ensure_db_ready(server_url, device_id, silent=silent):
        return

    # Acquire a simple filesystem lock so multiple syncs (threads/processes)
    # do not run concurrently and overwrite files/.part files causing corruption.
    # Stale locks are auto-recovered.
    lock_acquired = acquire_sync_lock(SYNC_LOCK_FILE, silent=silent)
    if not lock_acquired:
        if not silent:
            print("Another sync is already running; skipping this run.")
        return

    sync_url = f"{server_url}/api/device/sync"
    payload = {"device_id": device_id}

    if not silent:
        print(f"Starting sync with {sync_url}...")

    try:
        response = requests.post(sync_url, json=payload)
        
        if response.status_code != 200:
            if not silent:
                print(f"Sync failed. Status: {response.status_code}, Body: {response.text}")
            return

        data = response.json()
        # Check response status
        status = data.get("status")
        
        # Scenario 1: No Active Schedule (or explicitly null schedule)
        # If the server says "no_active_schedule" matches the user's condition.
        # Also handling case where schedule is None but status is success (defensive).
        if status == "no_active_schedule" or data.get("schedule") is None:
            if not silent:
                print("Server reported no active schedule. Clearing local synchronization data.")
            
            # Create a dummy empty schedule structure.
            # Passing this into the existing logic below will cause:
            # 1. Schedule table update (to None/empty).
            # 2. Songs table: existing songs won't be in this new empty list -> they explicitly get deleted.
            # 3. Ads table: existing ads won't be in this new empty list -> they explicitly get deleted.
            schedule_data = {
                "schedule_id": None,
                "ad_interval": 0,
                "live_stream_url": None,
                "songs": [],
                "ads": [],
                "start_date": None,
                "end_date": None,
                "exception_dates": [],
                "time_slots": []
            }
            # Default is_live to False if no schedule
            is_live = False
            live_start_time = None
            live_end_time = None
            
        # Scenario 2: Other Errors
        elif status != "success":
            if not silent:
                print(f"Sync returned non-success status: {data}")
            return
            
        # Scenario 3: Success with data
        else:
             schedule_data = data.get("schedule", {})
             is_live = data.get("is_live", False)
             live_start_time = data.get("start_time")
             live_end_time = data.get("end_time")
             if not schedule_data and schedule_data != {}: # Empty dict is fine if that's what server sends, but None is handled above.
                 # This block might be redundant if the above check catches None, but good for safety if key is missing completely.
                 # If key is missing, get() returns {}, which is truthy-false.
                 # If we have an empty dict {} we probably want to treat it as empty schedule too.
                 pass

        # Update simple device config (next_location, pre_fix_announcement) from sync response
        try:
            update_config_from_sync(data)
        except Exception:
            pass
        
        # Double check to ensure we have a dictionary before proceeding
        if schedule_data is None:
             schedule_data = {}

        conn = sqlite3.connect(DB_FILE)
        cursor = conn.cursor()

        # --- 1. Handle Schedule ---
        new_schedule_id = schedule_data.get("schedule_id")
        new_ad_interval = schedule_data.get("ad_interval")
        new_start_date = schedule_data.get("start_date")
        new_end_date = schedule_data.get("end_date")
        # ads_override_to_song controls whether ads interrupt songs (True) or are scheduled before specific songs (False)
        new_ads_override = data.get("ads_override_to_song", schedule_data.get("ads_override_to_song", True))
        
        # Serialize lists to JSON
        new_exception_dates_raw = schedule_data.get("exception_dates", [])
        new_exception_dates = json.dumps(new_exception_dates_raw) if new_exception_dates_raw else json.dumps([])
        
        new_time_slots_raw = schedule_data.get("time_slots", [])
        new_time_slots = json.dumps(new_time_slots_raw) if new_time_slots_raw else json.dumps([])
        
        # live_stream_url can come from inside schedule object OR from the top-level response in some APIs, 
        # but based on the user JSON, it is inside 'schedule' AND top level 'live_stream_url' was mentioned in request... 
        # Actually user example: 
        # { "schedule": { ... }, "status": "success", "is_live": true, "live_stream_url": "..." }
        # So live_stream_url and is_live are top-level siblings of "schedule".
        
        new_live_steam_url = data.get("live_stream_url") # Prefer top-level as per user JSON
        if not new_live_steam_url:
            new_live_steam_url = schedule_data.get("live_stream_url") # Fallback to schedule object

        # next_location may be provided at top-level or inside schedule
        new_next_location = data.get('next_location') or schedule_data.get('next_location')
        # Normalize next_location: treat common placeholders as missing so we don't create announcements or download files for them.
        try:
            if isinstance(new_next_location, str):
                if new_next_location.strip() == '' or new_next_location.strip().upper() in ('N/A', 'NA', 'NONE', 'NULL', '-'):
                    new_next_location = None
        except Exception:
            new_next_location = None

        new_announce_station = 1 if (schedule_data.get('announce_station_name') or data.get('announce_station_name')) else 0
        # If there's no valid next_location, force-disable announcements
        if not new_next_location:
            new_announce_station = 0
        new_announce_after = schedule_data.get('station_name_play_after_second') or data.get('station_name_play_after_second') or 0

        # Persist schedule: clear any old rows and insert a single canonical schedule row
        # This avoids ambiguity when multiple NULL schedule_id rows exist (SQLite allows multiple NULLs
        # on UNIQUE columns) and ensures the DB always reflects the server-provided schedule.
        try:
            # Normalize booleans to integers
            is_live_int = 1 if is_live else 0
            new_ads_override_int = 1 if new_ads_override else 0

            # Remove any existing schedule rows to keep a single authoritative row
            cursor.execute("DELETE FROM schedule")

            cursor.execute("""
                INSERT INTO schedule (schedule_id, ad_interval, live_stream_url, is_live, ads_override_to_song, start_date, end_date, exception_dates, time_slots, live_start_time, live_end_time, next_location, announce_station_name, station_name_play_after_second) 
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (new_schedule_id, new_ad_interval, new_live_steam_url, is_live_int, new_ads_override_int,
                  new_start_date, new_end_date, new_exception_dates, new_time_slots,
                  live_start_time, live_end_time, new_next_location, new_announce_station, new_announce_after))

            if not silent:
                print(f"Schedule updated: ID {new_schedule_id}, Interval {new_ad_interval}, Live {is_live}")
            # Persist settings (if provided by server) into schedule.settings and top-level columns
            try:
                # Accept settings from top-level response or inside schedule object
                settings_payload = data.get('settings') if data.get('settings') is not None else schedule_data.get('settings')
                if settings_payload:
                    settings_json = json.dumps(settings_payload)
                    # Update settings column
                    try:
                        cursor.execute('UPDATE schedule SET settings = ?',(settings_json,))
                    except Exception:
                        pass
                    # Update individual columns if they exist
                    try:
                        cursor.execute("PRAGMA table_info(schedule)")
                        cols = [r[1] for r in cursor.fetchall()]
                    except Exception:
                        cols = []
                    updates = []
                    params = []
                    if 'song_volume_db' in cols and 'song_volume_db' in settings_payload:
                        updates.append('song_volume_db = ?')
                        params.append(settings_payload.get('song_volume_db'))
                    if 'ad_volume_db' in cols and 'ad_volume_db' in settings_payload:
                        updates.append('ad_volume_db = ?')
                        params.append(settings_payload.get('ad_volume_db'))
                    if 'announcement_volume_db' in cols and 'announcement_volume_db' in settings_payload:
                        updates.append('announcement_volume_db = ?')
                        params.append(settings_payload.get('announcement_volume_db'))
                    sv = settings_payload.get('streem_volume_db', settings_payload.get('stream_volume_db', None))
                    if ('streem_volume_db' in cols or 'stream_volume_db' in cols) and sv is not None:
                        # prefer typo column name if present
                        colname = 'streem_volume_db' if 'streem_volume_db' in cols else 'stream_volume_db'
                        updates.append(f"{colname} = ?")
                        params.append(sv)
                    if updates:
                        try:
                            sql = 'UPDATE schedule SET ' + ','.join(updates)
                            cursor.execute(sql, params)
                        except Exception:
                            pass
                    if not silent:
                        print(f"Persisted settings to schedule table: {settings_json}")
            except Exception:
                pass
        except Exception as e:
            if not silent:
                print(f"Error persisting schedule to DB: {e}")

        # --- 2. Handle Songs ---
        new_songs = schedule_data.get("songs", [])
        
        # Get existing songs from DB and keep a local set of available tracks for this sync
        cursor.execute("SELECT track_id, store_path FROM songs")
        existing_songs = {str(row[0]): row[1] for row in cursor.fetchall()} # Map track_id -> store_path

        # Also detect locally cached song media so DB can be rebuilt after DB recreation.
        local_song_files = {}
        try:
            if os.path.isdir(SONGS_DIR):
                for fname in os.listdir(SONGS_DIR):
                    if fname.lower().endswith('.mp3'):
                        tid = os.path.splitext(fname)[0]
                        local_song_files[tid] = os.path.join(SONGS_DIR, fname)
        except Exception:
            local_song_files = {}

        available_songs = set(existing_songs.keys())
        new_song_track_ids = set()

        # Process new songs list. If the same track_id appears multiple times in the
        # schedule, avoid downloading it more than once during this sync pass while
        # still updating DB metadata so it can be queued repeatedly.
        for song in new_songs:
            track_id = str(song.get("track_id", song.get("song_id")))
            new_song_track_ids.add(track_id)

            filename = f"{track_id}.mp3" # Simple filename based on track_id
            store_path = os.path.join(SONGS_DIR, filename)

            # If we already have the song locally (either from DB or downloaded earlier in this pass),
            # skip re-downloading and just update metadata.
            if track_id in available_songs or os.path.exists(store_path) or track_id in local_song_files:
                try:
                    cursor.execute('''
                        INSERT INTO songs (id, track_id, song_name, position, store_path)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(track_id) DO UPDATE SET
                            song_name = excluded.song_name,
                            position = excluded.position,
                            store_path = excluded.store_path
                    ''', (song.get("song_id"), track_id, song.get("song_name"), song.get("position"), store_path))
                except sqlite3.IntegrityError:
                    cursor.execute('''
                        UPDATE songs
                        SET song_name = ?, position = ?, store_path = ?
                        WHERE track_id = ?
                    ''', (song.get("song_name"), song.get("position"), store_path, track_id))
                available_songs.add(track_id)
                continue

            download_url = song.get("download_url")
            if download_url:
                # Normalize URL to use server_url if server returned localhost/relative URL
                download_url = normalize_download_url(download_url, server_url)
                # If the file is currently being played, avoid replacing it in-place.
                # Download to a pending file instead and allow replacement later.
                download_target = store_path
                try:
                    if os.path.exists(store_path + '.playing'):
                        download_target = store_path + '.pending'
                        if not silent:
                            print(f"Target {store_path} is currently playing; downloading to {download_target} instead.")
                except Exception:
                    pass

                if download_file(download_url, download_target, silent=silent):
                    # If we downloaded to a .pending file, try to atomically move it
                    # to the final store_path unless the file is currently playing.
                    try:
                        if download_target != store_path and os.path.exists(download_target):
                            try:
                                if os.path.exists(store_path + '.playing'):
                                    # Leave .pending in place; will be finalized later.
                                    if not silent:
                                        print(f"Downloaded to pending file {download_target}; finalization deferred because file is playing.")
                                else:
                                    # Move pending to final path
                                    os.replace(download_target, store_path)
                                    if not silent:
                                        print(f"Moved pending {download_target} -> {store_path}")
                            except Exception:
                                # Try rename fallback
                                try:
                                    os.rename(download_target, store_path)
                                except Exception:
                                    pass
                    except Exception:
                        pass

                    try:
                        cursor.execute('''
                            INSERT INTO songs (id, track_id, song_name, position, store_path)
                            VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT(track_id) DO UPDATE SET
                                song_name = excluded.song_name,
                                position = excluded.position,
                                store_path = excluded.store_path
                        ''', (song.get("song_id"), track_id, song.get("song_name"), song.get("position"), store_path))
                    except sqlite3.IntegrityError:
                        # Fallback: if ON CONFLICT isn't supported or another constraint
                        # error occurs, update the existing row instead of failing.
                        cursor.execute('''
                            UPDATE songs
                            SET song_name = ?, position = ?, store_path = ?
                            WHERE track_id = ?
                        ''', (song.get("song_name"), song.get("position"), store_path, track_id))
                    # Mark as available so subsequent duplicate entries in this pass won't trigger download
                    available_songs.add(track_id)
                    if not silent:
                        print(f"Added/updated song: {song.get('song_name')} (Track ID: {track_id})")
            elif os.path.exists(store_path):
                # No URL provided, but media exists locally. Rebuild DB entry.
                try:
                    cursor.execute('''
                        INSERT INTO songs (id, track_id, song_name, position, store_path)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(track_id) DO UPDATE SET
                            song_name = excluded.song_name,
                            position = excluded.position,
                            store_path = excluded.store_path
                    ''', (song.get("song_id"), track_id, song.get("song_name"), song.get("position"), store_path))
                except sqlite3.IntegrityError:
                    cursor.execute('''
                        UPDATE songs
                        SET song_name = ?, position = ?, store_path = ?
                        WHERE track_id = ?
                    ''', (song.get("song_name"), song.get("position"), store_path, track_id))
                available_songs.add(track_id)
            else:
                if not silent:
                    print(f"Song media not available for Track ID: {track_id}. Skipping DB row until file is available.")

        # Delete songs that are no longer in the new list
        for track_id, path in existing_songs.items():
            if track_id not in new_song_track_ids:
                # If the file is currently playing, skip deletion to avoid corrupting playback.
                try:
                    if os.path.exists(path + '.playing'):
                        if not silent:
                            print(f"Skipping deletion of {path} because it is currently playing.")
                        continue
                except Exception:
                    pass

                # Delete from DB
                cursor.execute("DELETE FROM songs WHERE track_id = ?", (track_id,))
                # Delete file
                if os.path.exists(path):
                    try:
                        os.remove(path)
                        if not silent:
                            print(f"Deleted old song file: {path}")
                    except OSError as e:
                        if not silent:
                            print(f"Error deleting file {path}: {e}")
                if not silent:
                    print(f"Removed song with Track ID: {track_id}")

        # Rebuild the playlist table to reflect schedule order (allows duplicates)
        try:
            cursor.execute('DELETE FROM playlist')
            for idx, song in enumerate(new_songs):
                track_id = str(song.get("track_id", song.get("song_id")))
                cursor.execute('INSERT INTO playlist (track_id, position) VALUES (?, ?)', (track_id, idx))
            if not silent:
                print(f"Rebuilt playlist with {len(new_songs)} entries (duplicates preserved).")
        except Exception as e:
            if not silent:
                print(f"Error rebuilding playlist: {e}")

        # --- 3. Handle Ads ---
        new_ads = schedule_data.get("ads", [])
        
        # Get existing ad files (by track_id) to decide which to download
        cursor.execute("SELECT DISTINCT track_id, store_path FROM ads")
        existing_ad_files = {str(row[0]): row[1] for row in cursor.fetchall()}

        # Also detect locally cached ad media so DB can be rebuilt after DB recreation.
        try:
            if os.path.isdir(ADS_DIR):
                for fname in os.listdir(ADS_DIR):
                    if fname.lower().endswith('.mp3'):
                        tid = os.path.splitext(fname)[0]
                        if tid not in existing_ad_files:
                            existing_ad_files[tid] = os.path.join(ADS_DIR, fname)
        except Exception:
            pass
        
        # Track which unique media files need to be downloaded
        ad_files_to_download = {}  # track_id -> (download_url, store_path)
        new_ad_track_ids = set()
        
        # First pass: identify unique media files to download
        for ad in new_ads:
            track_id = str(ad.get("track_id", ad.get("ad_id")))
            new_ad_track_ids.add(track_id)
            
            if track_id not in ad_files_to_download:
                filename = f"{track_id}.mp3"
                store_path = os.path.join(ADS_DIR, filename)
                download_url = ad.get("download_url")
                if download_url:
                    ad_files_to_download[track_id] = (download_url, store_path)
        
        # Download unique media files
        downloaded_files = set()
        for track_id, (download_url, store_path) in ad_files_to_download.items():
            if track_id in existing_ad_files and os.path.exists(existing_ad_files[track_id]):
                # File already exists, skip download unless URL changed
                downloaded_files.add(track_id)
                continue
            
            download_url = normalize_download_url(download_url, server_url)
            download_target = store_path
            
            try:
                if os.path.exists(store_path + '.playing'):
                    download_target = store_path + '.pending'
                    if not silent:
                        print(f"Target {store_path} is currently playing; downloading to {download_target} instead.")
            except Exception:
                pass
            
            if download_file(download_url, download_target, silent=silent):
                try:
                    if download_target != store_path and os.path.exists(download_target):
                        if os.path.exists(store_path + '.playing'):
                            if not silent:
                                print(f"Downloaded to pending file {download_target}; will finalize later.")
                        else:
                            os.replace(download_target, store_path)
                            if not silent:
                                print(f"Moved pending {download_target} -> {store_path}")
                except Exception:
                    try:
                        if download_target != store_path:
                            os.rename(download_target, store_path)
                    except Exception:
                        pass
                downloaded_files.add(track_id)
        
        # Clear ads table completely and rebuild (we'll rebuild from server data)
        # Compare with existing to see if anything changed
        cursor.execute("SELECT track_id, position, play_before_song_index, next_ad_interval FROM ads ORDER BY position")
        existing_ad_entries = cursor.fetchall()
        
        # Create a comparable list from new ads
        new_ad_entries = [(str(ad.get("track_id", ad.get("ad_id"))), 
                          ad.get("position"), 
                          ad.get("play_before_song_index"), 
                          ad.get("next_ad_interval")) for ad in new_ads]
        
        # Only rebuild if there are changes
        if existing_ad_entries != new_ad_entries:
            cursor.execute("DELETE FROM ads")
            
            # Second pass: Insert ALL ad entries from server (including duplicates with same track_id)
            for ad in new_ads:
                track_id = str(ad.get("track_id", ad.get("ad_id")))
                filename = f"{track_id}.mp3"
                store_path = os.path.join(ADS_DIR, filename)
                
                # Only insert if the media file exists or was downloaded
                media_available = (
                    track_id in downloaded_files
                    or (track_id in existing_ad_files and os.path.exists(existing_ad_files[track_id]))
                    or os.path.exists(store_path)
                )
                if not media_available:
                    if not silent:
                        print(f"Ad media not available for Track ID: {track_id}. Skipping schedule row.")
                    continue
                
                try:
                    cursor.execute('''
                        INSERT INTO ads (track_id, ad_name, position, slot_index, play_before_song_index, city_name, store_path, priority, next_ad_interval)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (track_id, ad.get("ad_name"), ad.get("position"), 
                          ad.get("slot_index"), ad.get("play_before_song_index"), 
                          ad.get("city_name"), store_path, ad.get("priority"), 
                          ad.get("next_ad_interval")))
                    if not silent:
                        print(f"Scheduled ad: {ad.get('ad_name')} (Track ID: {track_id}, Position: {ad.get('position')}, Before Song: {ad.get('play_before_song_index')})")
                except Exception as e:
                    if not silent:
                        print(f"Error inserting ad entry: {e}")
        else:
            if not silent:
                print("Ads schedule is up to date (no changes detected).")
        
        # Delete old ad files that are no longer in the schedule
        for track_id, path in existing_ad_files.items():
            if track_id not in new_ad_track_ids:
                try:
                    if os.path.exists(path + '.playing'):
                        if not silent:
                            print(f"Skipping deletion of {path} because it is currently playing.")
                        continue
                except Exception:
                    pass
                
                if os.path.exists(path):
                    try:
                        os.remove(path)
                        if not silent:
                            print(f"Deleted old ad file: {path}")
                    except OSError as e:
                        if not silent:
                            print(f"Error deleting file {path}: {e}")

        conn.commit()
        conn.close()
        try:
            maintain_db_backup(silent=True)
        except Exception:
            pass
        if not silent:
            print("Sync completed successfully.")
        
        # Validate downloaded files and remove corrupt ones
        validate_media_files(silent=silent)

    except requests.exceptions.ConnectionError:
        if not silent:
            print(f"Error: Could not connect to server at {sync_url}.")
    except Exception as e:
        if not silent:
            print(f"An unexpected error occurred during sync: {e}")
            # Print full traceback for debugging (optional)
            import traceback
            traceback.print_exc()
    finally:
        # Release lock if we created it
        try:
            if lock_acquired and os.path.exists(SYNC_LOCK_FILE):
                os.remove(SYNC_LOCK_FILE)
        except Exception:
            pass


def auto_sync_worker():
    """
    Background worker function that performs sync every 60 seconds.
    This function runs in a separate thread and continuously syncs with the server.
    """
    print("Auto-sync worker started. Will sync every 60 seconds silently...")

    while True:
        try:
            # Immediately attempt a sync when the worker starts
            if check_internet(timeout=2):
                sync_device(silent=True)

            # Wait for 60 seconds before next sync
            time.sleep(60)

        except Exception:
            # Silently catch errors to avoid spamming console in background
            pass


def start_auto_sync():
    """
    Starts the auto-sync background thread.
    The thread is set as daemon so it will automatically stop when the main program exits.
    """
    sync_thread = threading.Thread(target=auto_sync_worker, daemon=True)
    sync_thread.start()
    print("Auto-sync thread started successfully.")


def load_config():
    """Load configuration from config.json file if it exists."""
    config_file = 'config.json'
    if os.path.exists(config_file):
        try:
            with open(config_file, 'r') as f:
                config = json.load(f)
                return config.get('server_url'), config.get('device_id')
        except Exception as e:
            print(f"Error loading config file: {e}")
            return None, None
    return None, None


def main():
    # Set up argument parser
    parser = argparse.ArgumentParser(description="Device Authentication and Sync Script")
    
    # Add arguments for server_url and device_id
    parser.add_argument('--server_url', required=False, help='The URL of the server (e.g., http://localhost:8000)')
    parser.add_argument('--device_id', required=False, help='The unique ID of this device')
    parser.add_argument('--sync', action='store_true', help='Perform synchronization')
    parser.add_argument('--play', action='store_true', help='Start the media player')
    
    args = parser.parse_args()
    
    # Try to get from command line arguments first, then from config file
    server_url = args.server_url
    device_id = args.device_id
    
    # If not provided via command line, load from config.json
    if not server_url or not device_id:
        config_url, config_id = load_config()
        if not server_url:
            server_url = config_url
        if not device_id:
            device_id = config_id
    
    if server_url:
        server_url = server_url.rstrip('/')
    
    # Ensure media directories exist
    ensure_directories()

    # If auth params are provided, try to authenticate/initialize
    if server_url and device_id:
        if check_internet():
            # Construct the API endpoint
            api_url = f"{server_url}/api/device/auth"
            
            # Prepare the payload
            payload = {
                "device_id": device_id
            }
            
            print(f"Connecting to {api_url}...")
            
            try:
                # Make the POST request
                response = requests.post(api_url, json=payload)
                
                # Check if the request was successful
                if response.status_code == 200:
                    print("Authentication successful!")
                    # Response should be {"status": "success", "device_id": ...}
                    data = response.json()
                    
                    if data.get("status") == "success":
                        # Initialize database and store auth details
                        init_db(server_url, device_id)
                        
                        # After successful auth, perform sync
                        sync_device(server_url, device_id)

                        # Auto-play after successful auth/sync
                        args.play = True
                    else:
                        print(f"Server returned unexpected status: {data}")
                        
                else:
                    print(f"Authentication failed. Status Code: {response.status_code}")
                    print(f"Response: {response.text}")
                    
            except requests.exceptions.ConnectionError:
                print(f"Error: Could not connect to server at {server_url}. Is it running?")
                # Fallback to offline playback using last synced data
                print("Server unavailable. Starting playback with existing local data.")
                args.play = True
            except Exception as e:
                print(f"An unexpected error occurred: {e}")
        else:
            print("Offline mode enabled. Skipping Authentication and Sync.")
            # If offline, we assume we should play using stored details
            args.play = True

    elif args.sync:
        if check_internet():
            # Just sync using stored credentials
            print("Initiating sync using stored credentials...")
            sync_device()
        else:
             print("Offline mode enabled. Skipping Sync.")

    else:
        # If play is NOT requested and NO other args, assume sync if creds exist?
        if not args.play:
            if check_internet():
                stored_url, stored_id = get_auth_config()
                if not stored_url or not stored_id:
                    stored_url, stored_id = load_config()
                if stored_url and stored_id:
                    print("Found stored credentials. Initiating sync...")
                    sync_device(stored_url, stored_id)
                else:
                    parser.print_help()
            else:
                 print("Offline mode enabled. Skipping Sync check.")
                 # If we are just running 'python main.py' and offline, maybe we should play?
                 # Assuming yes if DB exists.
                 if get_auth_config()[0]: # Check if we have any config
                     print("Offline but found stored config. Starting player...")
                     args.play = True
                 else:
                     print("Offline and no stored configuration found.")
                     parser.print_help()

    # Finally, check if we should play
    if args.play:
        # Start auto-sync in background before starting the player
        # This ensures sync happens every 60 seconds automatically
        start_auto_sync()
        
        from player import PlaybackManager
        manager = PlaybackManager()

        # Install signal handlers so systemd (SIGTERM) and manual interrupts
        # (SIGINT) will stop the player gracefully.
        try:
            import signal

            def _term_handler(signum, frame):
                print(f"Received signal {signum}; shutting down player...")
                try:
                    manager.stop()
                except Exception:
                    pass
                # allow a short grace period for cleanup
                sys.exit(0)

            signal.signal(signal.SIGTERM, _term_handler)
            signal.signal(signal.SIGINT, _term_handler)
        except Exception:
            pass

        manager.run()

if __name__ == "__main__":
    main()
