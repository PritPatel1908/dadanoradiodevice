import os
import sys

# Prefer ALSA driver and larger audio buffer on Linux to reduce underruns.
# Must set before importing pygame so SDL picks it up.
if sys.platform != 'win32':
    os.environ.setdefault('SDL_AUDIODRIVER', 'alsa')
    os.environ.setdefault('SDL_AUDIO_BUFFER_SIZE', '8192')

import pygame
import sqlite3
import time
import json
import importlib
import traceback
import requests
import threading
import io

# Optional VLC support: try to import, but continue if VLC (libvlc) is not installed
try:
    vlc = importlib.import_module('vlc')
    VLC_AVAILABLE = True
except Exception:
    vlc = None
    VLC_AVAILABLE = False

# Optional Mutagen for MP3 duration fallback
try:
    from mutagen.mp3 import MP3
    MUTAGEN_AVAILABLE = True
except Exception:
    MP3 = None
    MUTAGEN_AVAILABLE = False
import json
import datetime
from datetime import datetime as dt
import sys
import subprocess

# Define constants
DB_FILE = 'device.db'
BACKUP_DB_FILE = 'device_backup.db'

class PlaybackManager:
    """
    Manages media playback using pygame.mixer for reliable audio playback.
    Implements 3-layer priority: Songs -> Ads (interrupt) -> Live Stream (override all)
    
    Now includes comprehensive schedule verification:
    - Date Range (start_date, end_date)
    - Exception Dates (No playback on these dates)
    - Time Slots (Playback only during specific hours)
    - Live Stream Window (Priority live stream during specific times)
    """

    def __init__(self):
        # Initialize pygame mixer with a larger buffer to reduce ALSA underruns.
        # Use pre_init + pygame.init() so SDL receives the buffer setting early.
        try:
            pygame.mixer.pre_init(frequency=44100, size=-16, channels=2, buffer=8192)
            pygame.init()
            pygame.mixer.init()
        except Exception:
            # Fallbacks in case pre_init/init combination fails on some systems
            try:
                pygame.mixer.init(frequency=44100, size=-16, channels=2, buffer=4096)
            except Exception:
                # Last resort: default init
                pygame.mixer.init()
        # Ensure we have a few channels available for announcement playback
        try:
            pygame.mixer.set_num_channels(8)
        except Exception:
            pass
        
        # Initialize VLC for live streaming (optional)
        self.vlc_instance = None
        self.vlc_player = None
        if VLC_AVAILABLE:
            try:
                # Prefer ALSA on headless systems to avoid PulseAudio connection failures
                try:
                    self.vlc_instance = vlc.Instance('--no-xlib', '--aout=alsa')
                except Exception:
                    self.vlc_instance = vlc.Instance('--no-xlib')
                self.vlc_player = self.vlc_instance.media_player_new()
            except Exception:
                print("Warning: VLC available but failed to initialize. Live streaming disabled.")
                traceback.print_exc()
        
        # State variables
        self.song_queue = []
        self.ad_queue = []
        
        self.current_song_index = 0
        self.current_ad_index = 0

        # Ads behavior: if True ads will interrupt songs (interval-based). If False,
        # ads are scheduled to play before specific songs via `play_before_song_index`.
        self.ads_override_to_song = True
        # Mapping: song_index -> list of ad dicts to play before that song
        self.ads_before_song = {}
        # When playing ads that are tied to a song, backup the main ad_queue
        self.ad_queue_backup = None
        self._ads_playing_for_song = False
        self._ads_playing_for_song_mode = None
        self.pending_song_to_start = None
        self.pending_song_index = None
        
        # Schedule Configuration
        self.schedule_id = None
        self.ad_interval = 0
        self.live_url = None
        self.is_live_flag = False # Legacy manual flag
        self.start_date = None
        self.end_date = None
        self.exception_dates = []
        self.time_slots = []
        self.live_start_time = None
        self.live_end_time = None

        self.current_dynamic_interval = None # Stores the interval for the NEXT ad
        
        # Logic State
        self.last_ad_time = time.time()
        self.saved_song_time = 0.0  # In seconds
        self.active_layer = "IDLE"  # SONG, AD, LIVE, IDLE
        self.current_song_path = None
        self.current_log_id = None # ID of the current song log
        self.current_song_duration = 0 # Total duration of current song
        self.last_log_update_time = 0 
        
        # Track when current media started
        self.current_start_time = 0.0
        
        # Queue change detection
        # Stores hash of queue contents to detect changes
        self.last_song_queue_snapshot = None
        self.last_ad_queue_snapshot = None
        self.last_queue_check_time = time.time()
        # DB resilience state (must be set before first DB access in refresh_config)
        self.last_db_health_check = 0.0
        self.db_health_check_interval = 2.0
        self.last_db_backup_time = 0.0
        self.db_backup_interval = 15.0
        
        # Load initial configuration and queues
        self.refresh_config()
        self.load_queues()
        self.attempt_resume_from_db()
        # Sync state for sending unsynced ad logs
        self.last_sync_time = time.time()
        self.sync_interval = 120  # seconds (2 minutes)
        
        # Initialize queue snapshots after first load
        self.last_song_queue_snapshot = self._get_queue_snapshot('songs')
        self.last_ad_queue_snapshot = self._get_queue_snapshot('ads')
        # Running flag used to gracefully exit the main loop
        self._running = True
        
        # Announcement configuration/state
        self.announce_station_name = False
        self.station_name_play_after_second = 0
        self.next_location = None
        self.next_station_announce_time = None
        self.announcement_pending = None  # path to generated announcement wav
        self.announcement_sound = None  # in-memory announcement sound for live TTS
        self.announcement_source_type = 'none'  # live-tts | temp-file | persistent-file | none
        self.announcement_playing = False
        # Live TTS engine state (cached): avoids repeated PATH lookups and noisy logs.
        self.live_tts_engine = None
        self.live_tts_checked = False
        self.live_tts_unavailable_logged = False
        self.live_tts_ready_logged = False
        self.live_tts_gtts_unavailable_logged = False
        self.live_tts_gtts_ready_logged = False
        self.announcement_played_for_song = None  # song index for which announcement has been played
        self.announcement_scheduled_for_song = None
        self.announcement_is_temp = False
        self.pre_fix_announcement = None
        self.post_fix_announcement = None
        # How many seconds to take when fading song volume down/up for announcements
        self.announcement_fade_seconds = 2.0
        # Per-layer volume settings (decibels). Will be populated from `settings` if provided.
        # dB values: 0.0 means unity, negative reduces volume, positive would attempt amplification
        self.song_volume_db = 0.0
        self.ad_volume_db = 0.0
        self.announcement_volume_db = 0.0
        self.stream_volume_db = 0.0
        # Announcement processing tweaks: speed multiplier (>1 = faster), gain in dB
        self.announcement_speed = 1.25
        self.announcement_gain_db = 8.0
        # Pause duration after comma in announcement text.
        self.announcement_comma_pause_ms = 2000
        # How many dB to reduce the song when an announcement plays (negative value)
        self.announcement_duck_db = -30.0
        # Track current ad log id for updating end time when ad finishes
        self.current_ad_log_id = None

    def _load_announcement_affixes(self):
        """Load announcement prefix/suffix from config with runtime fallback."""
        pre = getattr(self, 'pre_fix_announcement', None)
        post = getattr(self, 'post_fix_announcement', None)
        try:
            cfg_path = os.path.join(os.path.dirname(__file__), 'device_config.json')
            if os.path.exists(cfg_path):
                with open(cfg_path, 'r', encoding='utf-8') as cf:
                    cobj = json.load(cf)
                    if 'pre_fix_announcement' in cobj:
                        pre = cobj.get('pre_fix_announcement')
                    if 'post_fix_announcement' in cobj:
                        post = cobj.get('post_fix_announcement')
        except Exception:
            pass
        return pre, post

    def _compose_announcement_text(self, location_text, translated_location=None, pre=None, post=None):
        """Compose final announcement text as pre + location + post when provided."""
        location_part = translated_location if translated_location else location_text
        try:
            if pre:
                final_text = f"{pre} {location_part}"
                if post:
                    final_text = f"{final_text} {post}"
                return final_text
            # Keep the default Gujarati fallback for older configs.
            final_text = f"આગળનું સ્ટેશન: {location_part}"
            if post:
                final_text = f"{final_text} {post}"
            return final_text
        except Exception:
            return f"આગળનું સ્ટેશન: {location_part}"

    def _espeak_pause_text(self, text):
        """Expand comma punctuation for a clearer pause in espeak output."""
        try:
            parts = [p.strip() for p in str(text).split(',') if p and p.strip()]
            if not parts:
                return str(text)
            if len(parts) == 1:
                return parts[0]
            return ' ... '.join(parts)
        except Exception:
            return str(text)

    def _apply_announcement_audio_tweaks(self, audio_seg, effects_module=None):
        """Apply configured speed and gain tweaks to announcement audio."""
        try:
            speed = float(getattr(self, 'announcement_speed', 1.0))
        except Exception:
            speed = 1.0
        if speed and speed > 1.0:
            try:
                if effects_module is not None:
                    audio_seg = effects_module.speedup(audio_seg, playback_speed=speed)
                else:
                    new_frame_rate = int(audio_seg.frame_rate * speed)
                    audio_seg = audio_seg._spawn(audio_seg.raw_data, overrides={'frame_rate': new_frame_rate})
                    audio_seg = audio_seg.set_frame_rate(44100)
            except Exception:
                pass

        try:
            gain_db = float(getattr(self, 'announcement_gain_db', 0.0))
        except Exception:
            gain_db = 0.0
        if gain_db:
            try:
                audio_seg = audio_seg.apply_gain(gain_db)
            except Exception:
                try:
                    audio_seg = audio_seg + gain_db
                except Exception:
                    pass
        return audio_seg

    def _build_gtts_audio_with_comma_pause(self, text, lang, AudioSegment, effects_module=None):
        """Build TTS audio with 1.5s silence inserted at every comma."""
        from gtts import gTTS

        parts = [p.strip() for p in str(text).split(',') if p and p.strip()]
        if not parts:
            parts = [str(text)]

        combined = AudioSegment.empty()
        pause_ms = int(getattr(self, 'announcement_comma_pause_ms', 2000) or 2000)
        for i, part in enumerate(parts):
            mp3_buf = io.BytesIO()
            tts = gTTS(text=part, lang=lang)
            tts.write_to_fp(mp3_buf)
            mp3_buf.seek(0)
            seg = AudioSegment.from_file(mp3_buf, format='mp3')
            combined += seg
            if i < len(parts) - 1:
                combined += AudioSegment.silent(duration=pause_ms)

        return self._apply_announcement_audio_tweaks(combined, effects_module)

    def _db_has_required_tables(self, db_file=DB_FILE):
        """Check DB health by validating required tables exist."""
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
        conn = None
        try:
            conn = sqlite3.connect(db_file)
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
            names = {r[0] for r in cursor.fetchall()}
            return required.issubset(names)
        except Exception:
            return False
        finally:
            try:
                if conn:
                    conn.close()
            except Exception:
                pass

    def _restore_db_from_backup(self):
        """Restore main DB from backup if backup is valid."""
        if not self._db_has_required_tables(BACKUP_DB_FILE):
            return False

        src = None
        dst = None
        tmp_file = DB_FILE + '.restore.tmp'
        try:
            src = sqlite3.connect(BACKUP_DB_FILE)
            dst = sqlite3.connect(tmp_file)
            src.backup(dst)
            dst.close()
            dst = None
            src.close()
            src = None
            os.replace(tmp_file, DB_FILE)
            print("[DB] Restored main DB from backup.")
            return self._db_has_required_tables(DB_FILE)
        except Exception:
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

    def _create_minimal_runtime_db(self):
        """Create minimum schema so runtime loop does not fail noisily."""
        conn = None
        try:
            conn = sqlite3.connect(DB_FILE)
            cursor = conn.cursor()
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS auth (
                    server_url TEXT,
                    device_id TEXT
                )
            ''')
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS schedule (
                    schedule_id INTEGER,
                    ad_interval INTEGER,
                    ads_override_to_song INTEGER DEFAULT 1,
                    live_stream_url TEXT,
                    is_live INTEGER DEFAULT 0,
                    start_date TEXT,
                    end_date TEXT,
                    exception_dates TEXT,
                    time_slots TEXT,
                    live_start_time TEXT,
                    live_end_time TEXT,
                    next_location TEXT,
                    announce_station_name INTEGER DEFAULT 0,
                    station_name_play_after_second INTEGER DEFAULT 0,
                    settings TEXT,
                    song_volume_db REAL DEFAULT 0.0,
                    ad_volume_db REAL DEFAULT 0.0,
                    announcement_volume_db REAL DEFAULT 0.0,
                    streem_volume_db REAL DEFAULT 0.0,
                    UNIQUE(schedule_id)
                )
            ''')
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS songs (
                    id INTEGER,
                    track_id TEXT UNIQUE,
                    song_name TEXT,
                    position INTEGER,
                    store_path TEXT
                )
            ''')
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS playlist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    track_id TEXT,
                    position INTEGER
                )
            ''')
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
                    next_ad_interval INTEGER
                )
            ''')
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS ad_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ad_track_id TEXT,
                    schedule_id INTEGER,
                    play_datetime TEXT,
                    play_date TEXT,
                    play_start_time TEXT,
                    play_end_time TEXT,
                    position INTEGER,
                    synced INTEGER DEFAULT 0,
                    is_played INTEGER DEFAULT 0
                )
            ''')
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
            conn.commit()
            print("[DB] Created minimal runtime DB schema.")
            return True
        except Exception:
            return False
        finally:
            try:
                if conn:
                    conn.close()
            except Exception:
                pass

    def _ensure_runtime_db_ready(self):
        """Best-effort DB recovery when DB is deleted during playback."""
        now = time.time()
        if now - self.last_db_health_check < self.db_health_check_interval:
            return
        self.last_db_health_check = now

        if self._db_has_required_tables(DB_FILE):
            return

        if self._restore_db_from_backup():
            return

        self._create_minimal_runtime_db()

    def _maintain_db_backup(self, force=False):
        """Periodically mirror main DB into backup DB."""
        now = time.time()
        if not force and now - self.last_db_backup_time < self.db_backup_interval:
            return
        self.last_db_backup_time = now

        if not self._db_has_required_tables(DB_FILE):
            return

        src = None
        dst = None
        tmp_file = BACKUP_DB_FILE + '.tmp'
        try:
            src = sqlite3.connect(DB_FILE)
            dst = sqlite3.connect(tmp_file)
            src.backup(dst)
            dst.close()
            dst = None
            src.close()
            src = None
            os.replace(tmp_file, BACKUP_DB_FILE)
        except Exception:
            pass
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

    def get_db_connection(self):
        """Creates and returns a connection to the SQLite database."""
        try:
            self._ensure_runtime_db_ready()
            conn = sqlite3.connect(DB_FILE)
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.Error as e:
            print(f"Database error: {e}")
            return None

    def ensure_ad_logs_schema(self):
        """Ensure ad_logs table has the new columns play_date, play_start_time, play_end_time.

        If columns are missing, attempt to add them using ALTER TABLE. This is safe to
        call repeatedly.
        """
        conn = self.get_db_connection()
        if not conn:
            return
        try:
            cursor = conn.cursor()
            try:
                cursor.execute("PRAGMA table_info(ad_logs)")
                cols = [row['name'] for row in cursor.fetchall()]
            except Exception:
                cols = []

            to_add = []
            if 'play_date' not in cols:
                to_add.append(("play_date", "TEXT"))
            if 'play_start_time' not in cols:
                to_add.append(("play_start_time", "TEXT"))
            if 'play_end_time' not in cols:
                to_add.append(("play_end_time", "TEXT"))

            for name, ctype in to_add:
                try:
                    cursor.execute(f"ALTER TABLE ad_logs ADD COLUMN {name} {ctype}")
                except Exception:
                    # If ALTER TABLE fails (old SQLite?), ignore and continue
                    pass
            conn.commit()
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def get_duration_vlc(self, path):
        """Get duration of audio file in seconds.

        Uses libVLC if available, else falls back to Mutagen (if installed),
        otherwise returns 0.
        """
        # 1) Try VLC if initialized
        try:
            if self.vlc_instance:
                m = self.vlc_instance.media_new(path)
                # parse with timeout if necessary
                m.parse()
                duration_ms = m.get_duration()
                return duration_ms / 1000.0 if duration_ms and duration_ms > 0 else 0
        except Exception:
            pass

        # 2) Try Mutagen for MP3 files
        try:
            if MUTAGEN_AVAILABLE and path.lower().endswith('.mp3'):
                audio = MP3(path)
                return float(audio.info.length)
        except Exception:
            pass

        # 3) Fallback
        return 0

    def _db_to_linear(self, db_value):
        """Convert decibel value to linear volume for pygame (0.0-1.0).

        Uses 20*log10 convention: linear = 10^(dB/20).
        Clamps values to [0.0, 1.0]. If db_value is None or invalid, returns 1.0.
        """
        try:
            val = float(db_value)
        except Exception:
            return 1.0

        # Backwards-compatible handling:
        # - If value looks like a percentage (1..100) treat it as linear percent.
        # - Otherwise treat value as dB and convert using 10^(dB/20).
        try:
            if val > 1 and val <= 100:
                # Treat as percent (e.g., 50 -> 0.5)
                linear = val / 100.0
            else:
                linear = 10 ** (val / 20.0)
        except Exception:
            linear = 1.0

        # Clamp to reasonable range for pygame: 0..1
        if linear < 0.0:
            linear = 0.0
        if linear > 1.0:
            linear = 1.0
        return linear

    def _apply_current_volume(self):
        """Apply current in-memory volume settings immediately to the active layer."""
        try:
            # Decide which dB value should apply
            vol_db = 0.0
            if getattr(self, 'active_layer', None) == 'LIVE':
                vol_db = getattr(self, 'stream_volume_db', 0.0)
            elif getattr(self, 'active_layer', None) == 'AD':
                if getattr(self, 'announcement_playing', False):
                    vol_db = getattr(self, 'announcement_volume_db', getattr(self, 'ad_volume_db', 0.0))
                else:
                    vol_db = getattr(self, 'ad_volume_db', 0.0)
            else:
                vol_db = getattr(self, 'song_volume_db', 0.0)

            lin = self._db_to_linear(vol_db)
            # Apply to pygame if not live
            try:
                if getattr(self, 'active_layer', None) != 'LIVE':
                    pygame.mixer.music.set_volume(lin)
                    print(f"[VOL] Applied live update pygame volume: layer={getattr(self,'active_layer',None)} db={vol_db} linear={lin}")
                else:
                    # VLC expects 0..100
                    if self.vlc_player and VLC_AVAILABLE:
                        pct = int(max(0, min(100, round(lin * 100))))
                        try:
                            self.vlc_player.audio_set_volume(pct)
                            print(f"[VOL] Applied live update VLC volume: db={vol_db} linear={lin} pct={pct}")
                        except Exception:
                            pass
            except Exception:
                pass
        except Exception:
            pass

    def apply_and_persist_settings(self, settings_payload):
        """Apply settings from a server response (dict or JSON string), persist to DB.

        This will update the `schedule` table's `settings` column (as JSON) and
        also write top-level columns `song_volume_db`, `ad_volume_db`,
        `announcement_volume_db`, and `streem_volume_db` (if present) so
        `refresh_config()` and other processes can pick them up.

        Call this when you receive the schedule response from server so the
        player immediately uses provided volume settings.
        """
        try:
            if isinstance(settings_payload, str):
                try:
                    settings = json.loads(settings_payload)
                except Exception:
                    return False
            elif isinstance(settings_payload, dict):
                settings = settings_payload
            else:
                return False

            # Update in-memory values first so player can use them immediately
            try:
                if 'song_volume_db' in settings:
                    self.song_volume_db = float(settings.get('song_volume_db', self.song_volume_db))
            except Exception:
                pass
            try:
                if 'ad_volume_db' in settings:
                    self.ad_volume_db = float(settings.get('ad_volume_db', self.ad_volume_db))
            except Exception:
                pass
            try:
                if 'announcement_volume_db' in settings:
                    self.announcement_volume_db = float(settings.get('announcement_volume_db', self.announcement_volume_db))
            except Exception:
                pass
            try:
                sv = settings.get('streem_volume_db', settings.get('stream_volume_db', None))
                if sv is not None:
                    self.stream_volume_db = float(sv)
            except Exception:
                pass

            # Persist into schedule table (settings JSON and individual columns)
            conn = self.get_db_connection()
            if not conn:
                return True
            try:
                cursor = conn.cursor()
                # Ensure schedule row exists
                cursor.execute('SELECT schedule_id FROM schedule LIMIT 1')
                row = cursor.fetchone()
                settings_json = json.dumps(settings)
                if row:
                    # Update settings JSON and any top-level columns if table has them
                    try:
                        cursor.execute('UPDATE schedule SET settings = ? WHERE schedule_id = ?', (settings_json, row['schedule_id']))
                    except Exception:
                        try:
                            cursor.execute('UPDATE schedule SET settings = ? ', (settings_json,))
                        except Exception:
                            pass
                    # Try to update individual columns if they exist
                    try:
                        cursor.execute("PRAGMA table_info(schedule)")
                        cols = [r['name'] for r in cursor.fetchall()]
                    except Exception:
                        cols = []
                    updates = []
                    params = []
                    if 'song_volume_db' in cols and 'song_volume_db' in settings:
                        updates.append('song_volume_db = ?')
                        params.append(settings.get('song_volume_db'))
                    if 'ad_volume_db' in cols and 'ad_volume_db' in settings:
                        updates.append('ad_volume_db = ?')
                        params.append(settings.get('ad_volume_db'))
                    if 'announcement_volume_db' in cols and 'announcement_volume_db' in settings:
                        updates.append('announcement_volume_db = ?')
                        params.append(settings.get('announcement_volume_db'))
                    svcol = settings.get('streem_volume_db', settings.get('stream_volume_db', None))
                    if 'streem_volume_db' in cols and svcol is not None:
                        updates.append('streem_volume_db = ?')
                        params.append(svcol)
                    if updates:
                        try:
                            sql = 'UPDATE schedule SET ' + ','.join(updates) + ' WHERE schedule_id = ?'
                            params.append(row['schedule_id'])
                            cursor.execute(sql, params)
                        except Exception:
                            pass
                else:
                    # No schedule row: try to insert one with settings column
                    try:
                        cursor.execute('INSERT INTO schedule (settings) VALUES (?)', (settings_json,))
                    except Exception:
                        pass
                conn.commit()
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

                # Read `device_config.json` for simple prefix/next_location overrides
                try:
                    cfg_path = os.path.join(os.path.dirname(__file__), 'device_config.json')
                    if os.path.exists(cfg_path):
                        try:
                            with open(cfg_path, 'r', encoding='utf-8') as cf:
                                cobj = json.load(cf)
                                # Use provided prefix if available
                                try:
                                    if cobj.get('pre_fix_announcement'):
                                        self.pre_fix_announcement = cobj.get('pre_fix_announcement')
                                except Exception:
                                    pass
                                try:
                                    if 'post_fix_announcement' in cobj:
                                        self.post_fix_announcement = cobj.get('post_fix_announcement')
                                except Exception:
                                    pass
                                # If schedule row didn't supply next_location, accept from config
                                try:
                                    if not self.next_location and cobj.get('next_location'):
                                        self.next_location = cobj.get('next_location')
                                except Exception:
                                    pass
                        except Exception:
                            pass
                except Exception:
                    pass

            try:
                print(f"[CFG] Applied and persisted settings: {settings_json}")
            except Exception:
                pass
            return True
        except Exception:
            return False

    def _log_song_start(self, track_id, duration):
        """Creates a new song log entry."""
        conn = self.get_db_connection()
        if not conn: return None
        try:
            cursor = conn.cursor()
            play_time = datetime.datetime.now().isoformat()
            cursor.execute('''
                INSERT INTO song_logs (song_track_id, schedule_id, play_datetime, duration_played, total_duration, is_complete)
                VALUES (?, ?, ?, 0, ?, 0)
            ''', (track_id, self.schedule_id, play_time, duration))
            conn.commit()
            return cursor.lastrowid
        except Exception as e:
            print(f"Error logging song start: {e}")
            return None
        finally:
            conn.close()

    def _update_song_log(self, log_id, duration_played, is_complete=False):
        """Updates the duration_played of an existing song log."""
        if not log_id: return
        conn = self.get_db_connection()
        if not conn: return
        try:
            cursor = conn.cursor()
            cursor.execute('''
                UPDATE song_logs 
                SET duration_played = ?, is_complete = ?
                WHERE id = ?
            ''', (duration_played, 1 if is_complete else 0, log_id))
            conn.commit()
        except Exception as e:
            print(f"Error updating song log: {e}")
        finally:
            conn.close()

    def _log_ad_play(self, track_id, position):
        """Logs an ad playback."""
        # Ensure schema supports new columns before inserting
        try:
            self.ensure_ad_logs_schema()
        except Exception:
            pass

        conn = self.get_db_connection()
        if not conn: return
        try:
            cursor = conn.cursor()
            # Record separate date and times: play_date, play_start_time, play_end_time
            now = datetime.datetime.now()
            play_date = now.date().isoformat()
            # store times as HH:MM:SS
            play_start_time = now.time().isoformat(timespec='seconds')
            play_end_time = None
            cursor.execute('''
                INSERT INTO ad_logs (ad_track_id, schedule_id, play_date, play_start_time, play_end_time, position, synced, is_played)
                VALUES (?, ?, ?, ?, ?, ?, 0, 1)
            ''', (track_id, self.schedule_id, play_date, play_start_time, play_end_time, position))
            conn.commit()
            logid = cursor.lastrowid
            # track current ad log for updating end time later
            try:
                self.current_ad_log_id = int(logid)
            except Exception:
                self.current_ad_log_id = logid
            return logid
        except Exception as e:
            print(f"Error logging ad: {e}")
            return None
        finally:
            conn.close()

    def _update_ad_log_end(self, log_id):
        """Update an ad_log's end time when ad playback finishes."""
        if not log_id:
            return False
        try:
            self.ensure_ad_logs_schema()
        except Exception:
            pass
        conn = self.get_db_connection()
        if not conn:
            return False
        try:
            cursor = conn.cursor()
            now = datetime.datetime.now()
            play_end_time = now.time().isoformat(timespec='seconds')
            # Also ensure play_date exists; update only end time.
            cursor.execute('UPDATE ad_logs SET play_end_time = ? WHERE id = ?', (play_end_time, log_id))
            conn.commit()
            return True
        except Exception as e:
            print(f"Error updating ad end time: {e}")
            return False
        finally:
            conn.close()

    def _send_ad_log_to_server(self, ad_log_id, ad_track_id):
        """Send an ad play log to remote server and mark synced on success."""
        if not ad_log_id:
            return False

        # Read server_url and device_id from local DB
        try:
            conn = sqlite3.connect(DB_FILE)
            cursor = conn.cursor()
            cursor.execute('SELECT server_url, device_id FROM auth LIMIT 1')
            row = cursor.fetchone()
            conn.close()
            if not row:
                return False
            server_url, device_id = row[0], row[1]
        except Exception:
            return False

        if not server_url or not device_id:
            return False

        # Prepare payload
        try:
            # Try to read play_date/start/end from the ad_log row
            play_date = None
            play_start_time = None
            play_end_time = None
            try:
                conn = sqlite3.connect(DB_FILE)
                cursor = conn.cursor()
                cursor.execute('SELECT play_date, play_start_time, play_end_time FROM ad_logs WHERE id = ?', (ad_log_id,))
                r = cursor.fetchone()
                conn.close()
                if r:
                    try:
                        play_date = r[0]
                        play_start_time = r[1]
                        play_end_time = r[2]
                    except Exception:
                        pass
            except Exception:
                # Fallback: older schema might have play_datetime
                try:
                    conn = sqlite3.connect(DB_FILE)
                    cursor = conn.cursor()
                    cursor.execute('SELECT play_datetime FROM ad_logs WHERE id = ?', (ad_log_id,))
                    r2 = cursor.fetchone()
                    conn.close()
                    if r2 and r2[0]:
                        try:
                            dtobj = datetime.datetime.fromisoformat(r2[0])
                            play_date = dtobj.date().isoformat()
                            play_start_time = dtobj.time().isoformat(timespec='seconds')
                        except Exception:
                            play_date = None
                            play_start_time = None
                except Exception:
                    pass

            payload = {
                'device_id': device_id,
                'ad_id': ad_track_id,
                'play_date': play_date,
                'play_start_time': play_start_time,
                'play_end_time': play_end_time
            }
            url = server_url.rstrip('/') + '/api/logs'
            headers = {'Content-Type': 'application/json'}
            resp = requests.post(url, json=payload, headers=headers, timeout=10)
            if resp.status_code >= 200 and resp.status_code < 300:
                # Mark as synced
                try:
                    conn = sqlite3.connect(DB_FILE)
                    cursor = conn.cursor()
                    cursor.execute('UPDATE ad_logs SET synced = 1 WHERE id = ?', (ad_log_id,))
                    conn.commit()
                    conn.close()
                except Exception:
                    pass
                return True
        except Exception:
            pass

        return False

    def _sync_unsent_ad_logs(self):
        """Find unsynced ad_logs and attempt to send them to server."""
        try:
            conn = self.get_db_connection()
            if not conn:
                return
            cursor = conn.cursor()
            # Try new schema first
            try:
                cursor.execute('SELECT id, ad_track_id, play_date, play_start_time, play_end_time FROM ad_logs WHERE synced = 0 AND is_played = 1 ORDER BY id ASC')
                rows = cursor.fetchall()
            except Exception:
                # Fallback to older schema with play_datetime
                try:
                    cursor.execute('SELECT id, ad_track_id, play_datetime FROM ad_logs WHERE synced = 0 AND is_played = 1 ORDER BY id ASC')
                    rows = cursor.fetchall()
                except Exception:
                    rows = []
            conn.close()
        except Exception:
            return

        # No unsent rows -> nothing to do
        if not rows:
            return

        # Read server_url and device_id from local DB
        try:
            conn = sqlite3.connect(DB_FILE)
            cursor = conn.cursor()
            cursor.execute('SELECT server_url, device_id FROM auth LIMIT 1')
            auth_row = cursor.fetchone()
            conn.close()
            if not auth_row:
                return
            server_url, device_id = auth_row[0], auth_row[1]
        except Exception:
            return

        if not server_url or not device_id:
            return

        # Build batch payload and list of ids to mark as synced on success
        payloads = []
        ids = []
        for r in rows:
            try:
                # r can be sqlite3.Row or tuple depending on fetch
                ad_log_id = r['id'] if isinstance(r, sqlite3.Row) and 'id' in r.keys() else r[0]
                ad_track_id = r['ad_track_id'] if isinstance(r, sqlite3.Row) and 'ad_track_id' in r.keys() else r[1]

                play_date = None
                play_start_time = None
                play_end_time = None

                if isinstance(r, sqlite3.Row):
                    # New schema
                    if 'play_date' in r.keys():
                        play_date = r['play_date']
                        play_start_time = r['play_start_time'] if 'play_start_time' in r.keys() else None
                        play_end_time = r['play_end_time'] if 'play_end_time' in r.keys() else None
                    # Fallback: older schema
                    elif 'play_datetime' in r.keys():
                        try:
                            pd = r['play_datetime']
                            parsed = None
                            try:
                                parsed = datetime.datetime.fromisoformat(pd)
                            except Exception:
                                try:
                                    parsed = dt.strptime(pd, "%Y-%m-%dT%H:%M:%S.%f")
                                except Exception:
                                    parsed = None
                            if parsed:
                                play_date = parsed.date().isoformat()
                                play_start_time = parsed.time().isoformat(timespec='seconds')
                        except Exception:
                            pass
                else:
                    # tuple fallback from the older query: (id, ad_track_id, play_datetime)
                    if len(r) > 2:
                        try:
                            pd = r[2]
                            parsed = None
                            try:
                                parsed = datetime.datetime.fromisoformat(pd)
                            except Exception:
                                try:
                                    parsed = dt.strptime(pd, "%Y-%m-%dT%H:%M:%S.%f")
                                except Exception:
                                    parsed = None
                            if parsed:
                                play_date = parsed.date().isoformat()
                                play_start_time = parsed.time().isoformat(timespec='seconds')
                        except Exception:
                            pass

                payloads.append({
                    'device_id': device_id,
                    'ad_id': ad_track_id,
                    'play_date': play_date,
                    'play_start_time': play_start_time,
                    'play_end_time': play_end_time
                })
                ids.append(ad_log_id)
            except Exception:
                continue

        if not payloads:
            return

        try:
            url = server_url.rstrip('/') + '/api/logs'
            headers = {'Content-Type': 'application/json'}
            resp = requests.post(url, json=payloads, headers=headers, timeout=10)
            if resp.status_code >= 200 and resp.status_code < 300:
                # Mark all sent records as synced
                try:
                    conn = sqlite3.connect(DB_FILE)
                    cursor = conn.cursor()
                    placeholders = ','.join('?' for _ in ids)
                    cursor.execute(f'UPDATE ad_logs SET synced = 1 WHERE id IN ({placeholders})', ids)
                    conn.commit()
                    conn.close()
                except Exception:
                    pass
        except Exception:
            pass

    def refresh_config(self):
        """
        Fetch latest schedule/config from DB.
        Now includes start/end dates, exception dates, time slots, and live stream window.
        """
        conn = self.get_db_connection()
        if not conn:
            return

        try:
            cursor = conn.cursor()
            # Fetch extended configuration from schedule table
            # Use SELECT * so missing/new columns don't break older DB schemas.
            cursor.execute("SELECT * FROM schedule LIMIT 1")
            row = cursor.fetchone()
            if row:
                # Use dict-like access if possible, but guard every field since DB schema may vary.
                def get(key, default=None):
                    try:
                        return row[key]
                    except Exception:
                        try:
                            return row[0] if key == 'schedule_id' else default
                        except Exception:
                            return default

                self.schedule_id = get('schedule_id', self.schedule_id)
                self.ad_interval = get('ad_interval', self.ad_interval) or 0
                try:
                    self.ads_override_to_song = bool(get('ads_override_to_song', self.ads_override_to_song))
                except Exception:
                    self.ads_override_to_song = True
                self.live_url = get('live_stream_url', self.live_url)
                try:
                    self.is_live_flag = bool(get('is_live', self.is_live_flag))
                except Exception:
                    pass

                self.start_date = get('start_date', self.start_date)
                self.end_date = get('end_date', self.end_date)

                # Parse JSON fields safely
                try:
                    exc = get('exception_dates', None)
                    self.exception_dates = json.loads(exc) if exc else []
                except Exception:
                    self.exception_dates = []

                try:
                    ts = get('time_slots', None)
                    self.time_slots = json.loads(ts) if ts else []
                except Exception:
                    self.time_slots = []

                self.live_start_time = get('live_start_time', self.live_start_time)
                self.live_end_time = get('live_end_time', self.live_end_time)

                # New announcement-related fields (may be provided by server)
                try:
                    self.announce_station_name = bool(get('announce_station_name', self.announce_station_name))
                except Exception:
                    self.announce_station_name = False

                try:
                    val = get('station_name_play_after_second', None)
                    if val is not None:
                        self.station_name_play_after_second = int(val)
                except Exception:
                    pass

                # next_location may be available either on schedule row or injected elsewhere
                try:
                    self.next_location = get('next_location', self.next_location)
                except Exception:
                    pass

                # Also accept overrides from local `device_config.json` so manual
                # edits to that file (or sync updates that write it) take effect
                # immediately without requiring the schedule row to change.
                try:
                    cfg_path = os.path.join(os.path.dirname(__file__), 'device_config.json')
                    if os.path.exists(cfg_path):
                        try:
                            with open(cfg_path, 'r', encoding='utf-8') as cf:
                                cobj = json.load(cf)
                                if cobj.get('next_location') is not None:
                                    self.next_location = cobj.get('next_location')
                                # also accept prefix updates into runtime field
                                try:
                                    if cobj.get('pre_fix_announcement'):
                                        self.pre_fix_announcement = cobj.get('pre_fix_announcement')
                                except Exception:
                                    pass
                                try:
                                    if 'post_fix_announcement' in cobj:
                                        self.post_fix_announcement = cobj.get('post_fix_announcement')
                                except Exception:
                                    pass
                        except Exception:
                            pass
                except Exception:
                    pass
                # Parse per-layer settings JSON if provided in schedule row
                try:
                    settings_raw = get('settings', None)
                    if settings_raw:
                        # settings may be a JSON string or already a dict
                        if isinstance(settings_raw, str):
                            try:
                                settings = json.loads(settings_raw)
                            except Exception:
                                settings = {}
                        elif isinstance(settings_raw, dict):
                            settings = settings_raw
                        else:
                            settings = {}

                        try:
                            if 'song_volume_db' in settings:
                                self.song_volume_db = float(settings.get('song_volume_db', self.song_volume_db))
                        except Exception:
                            pass
                        try:
                            if 'ad_volume_db' in settings:
                                self.ad_volume_db = float(settings.get('ad_volume_db', self.ad_volume_db))
                        except Exception:
                            pass
                        try:
                            if 'announcement_volume_db' in settings:
                                self.announcement_volume_db = float(settings.get('announcement_volume_db', self.announcement_volume_db))
                        except Exception:
                            pass
                        # Accept both 'streem_volume_db' (typo from API) and 'stream_volume_db'
                        try:
                            sv = settings.get('streem_volume_db', settings.get('stream_volume_db', None))
                            if sv is not None:
                                self.stream_volume_db = float(sv)
                        except Exception:
                            pass
                except Exception:
                    pass

                # Also accept direct columns on the schedule row (not wrapped in `settings`)
                try:
                    sval = get('song_volume_db', None)
                    if sval is not None:
                        self.song_volume_db = float(sval)
                except Exception:
                    pass
                try:
                    aval = get('ad_volume_db', None)
                    if aval is not None:
                        self.ad_volume_db = float(aval)
                except Exception:
                    pass
                try:
                    anval = get('announcement_volume_db', None)
                    if anval is not None:
                        self.announcement_volume_db = float(anval)
                except Exception:
                    pass
                try:
                    svcol = get('streem_volume_db', get('stream_volume_db', None))
                    if svcol is not None:
                        self.stream_volume_db = float(svcol)
                except Exception:
                    pass

                # Compare against previous in-memory values and apply if changed
                try:
                    if hasattr(self, '_last_applied_volumes'):
                        last = self._last_applied_volumes
                    else:
                        last = {}
                    # Build current snapshot
                    current = {
                        'song': float(self.song_volume_db),
                        'ad': float(self.ad_volume_db),
                        'announcement': float(self.announcement_volume_db),
                        'stream': float(self.stream_volume_db)
                    }
                    if last != current:
                        try:
                            print(f"[CFG] Volumes (dB): song={self.song_volume_db}, ad={self.ad_volume_db}, announcement={self.announcement_volume_db}, stream={self.stream_volume_db}")
                        except Exception:
                            pass
                        # Store snapshot and apply immediately
                        self._last_applied_volumes = current
                        try:
                            self._apply_current_volume()
                        except Exception:
                            pass
                except Exception:
                    pass
                except Exception:
                    pass
            else:
                # Reset if no schedule found
                self.schedule_id = None
                self.ad_interval = 0
                self.live_url = None
                self.is_live_flag = False
                self.start_date = None
                self.end_date = None
                self.exception_dates = []
                self.time_slots = []
                self.live_start_time = None
                self.live_end_time = None
                
        except Exception as e:
            print(f"Error reading config: {e}")
        finally:
            conn.close()

        # If `next_location` (station name) was updated in DB/config while a song
        # is already playing, ensure we schedule its announcement immediately
        # so the station name doesn't wait until the next song change.
        try:
            if (getattr(self, 'announce_station_name', False)
                    and getattr(self, 'station_name_play_after_second', 0)
                    and getattr(self, 'next_location', None)):
                # Only schedule when currently playing a song and not already
                # scheduled for this song index.
                if getattr(self, 'active_layer', None) == 'SONG' and self.song_queue:
                    cur_idx = int(self.current_song_index) if self.current_song_index is not None else 0
                    # Regenerate when not already scheduled for this song OR when the
                    # target `next_location` changed since the announcement was created.
                    if (getattr(self, 'announcement_scheduled_for_song', None) != cur_idx
                            or getattr(self, 'announcement_location_used', None) != getattr(self, 'next_location', None)):
                        # Regenerate announcement if missing or prefix changed
                        try:
                            # Remove stale temp if prefix changed
                            prefix_used = getattr(self, 'announcement_prefix_used', None)
                            suffix_used = getattr(self, 'announcement_postfix_used', None)
                            cur_prefix = None
                            cur_suffix = None
                            try:
                                cfg_path = os.path.join(os.path.dirname(__file__), 'device_config.json')
                                if os.path.exists(cfg_path):
                                    with open(cfg_path, 'r', encoding='utf-8') as cf:
                                        cobj = json.load(cf)
                                        cur_prefix = cobj.get('pre_fix_announcement')
                                        cur_suffix = cobj.get('post_fix_announcement')
                            except Exception:
                                cur_prefix = getattr(self, 'pre_fix_announcement', None)
                                cur_suffix = getattr(self, 'post_fix_announcement', None)

                            if ((self.announcement_pending or self.announcement_sound)
                                    and ((prefix_used is not None and prefix_used != cur_prefix)
                                         or (suffix_used is not None and suffix_used != cur_suffix))):
                                try:
                                    if self.announcement_is_temp and self.announcement_pending and os.path.exists(self.announcement_pending):
                                        os.remove(self.announcement_pending)
                                except Exception:
                                    pass
                                self.announcement_pending = None
                                self.announcement_sound = None
                                self.announcement_source_type = 'none'
                                self.announcement_is_temp = False

                            # If the announcement was generated for a different location,
                            # discard it so we regenerate using the updated `next_location`.
                            try:
                                if (self.announcement_pending or self.announcement_sound) and getattr(self, 'announcement_location_used', None) != self.next_location:
                                    try:
                                        if self.announcement_is_temp and self.announcement_pending and os.path.exists(self.announcement_pending):
                                            os.remove(self.announcement_pending)
                                    except Exception:
                                        pass
                                    self.announcement_pending = None
                                    self.announcement_sound = None
                                    self.announcement_source_type = 'none'
                                    self.announcement_is_temp = False
                            except Exception:
                                pass

                            if not self.announcement_pending and not self.announcement_sound:
                                live = self.generate_live_announcement_sound(self.next_location)
                                if live:
                                    self.announcement_sound = live
                                    self.announcement_pending = None
                                    self.announcement_source_type = 'live-tts'
                                    self.announcement_is_temp = False
                                else:
                                    temp = self.generate_temp_announcement(self.next_location)
                                    if temp:
                                        self.announcement_pending = temp
                                        self.announcement_sound = None
                                        self.announcement_source_type = 'temp-file'
                                        self.announcement_is_temp = True
                                    else:
                                        self.announcement_pending = self.create_station_announcement(self.next_location)
                                        self.announcement_sound = None
                                        self.announcement_source_type = 'persistent-file'
                                        self.announcement_is_temp = False

                            if self.announcement_pending or self.announcement_sound:
                                # Record which location string was used so we can detect
                                # mid-song updates and regenerate if needed.
                                try:
                                    self.announcement_location_used = self.next_location
                                except Exception:
                                    pass
                                self.next_station_announce_time = time.time() + float(self.station_name_play_after_second)
                                self.announcement_playing = False
                                self.announcement_scheduled_for_song = cur_idx
                        except Exception:
                            pass
        except Exception:
            pass

    def _get_queue_snapshot(self, queue_type):
        """
        Get a snapshot of current queue from database.
        Used to detect if queue has changed since last check.
        
        Args:
            queue_type (str): Either 'songs' or 'ads'
            
        Returns:
            str: Hash representation of the queue (concatenated track paths)
        """
        conn = self.get_db_connection()
        if not conn:
            return ""
        
        try:
            cursor = conn.cursor()
            
            if queue_type == 'songs':
                # Use the playlist table to preserve duplicates and order, joining to songs
                cursor.execute("SELECT p.position, s.store_path FROM playlist p LEFT JOIN songs s ON p.track_id = s.track_id ORDER BY p.position ASC")
                paths = [row['store_path'] if row['store_path'] else '' for row in cursor.fetchall()]
                return "|".join(paths)
            else:  # ads
                if self.ads_override_to_song:
                    cursor.execute("SELECT store_path, next_ad_interval FROM ads ORDER BY position ASC")
                    # Include interval in hash to detect updates
                    items = [f"{row['store_path']}:{row['next_ad_interval']}" for row in cursor.fetchall()]
                else:
                    # When ads are scheduled before songs, include play_before_song_index and position
                    cursor.execute("SELECT store_path, play_before_song_index, position FROM ads ORDER BY play_before_song_index ASC, position ASC")
                    items = [f"{row['store_path']}:{row['play_before_song_index']}:{row['position']}" for row in cursor.fetchall()]
                return "|".join(items)
            
        except Exception as e:
            print(f"Error getting queue snapshot: {e}")
            return ""
        finally:
            conn.close()
    
    def load_queues(self):
        """Load songs and ads into queues based on position."""
        conn = self.get_db_connection()
        if not conn:
            return

        try:
            cursor = conn.cursor()
            
            # Load Songs from playlist (preserve duplicates/order) and map to stored paths
            cursor.execute("SELECT p.position, s.store_path FROM playlist p LEFT JOIN songs s ON p.track_id = s.track_id ORDER BY p.position ASC")
            rows = cursor.fetchall()
            self.song_queue = [row['store_path'] for row in rows if row['store_path']]
            
            # Load Ads
            # Ads behavior depends on ads_override_to_song flag
            if self.ads_override_to_song:
                # Store as list of dicts: {'path': ..., 'next_interval': ...}
                cursor.execute("SELECT store_path, next_ad_interval FROM ads ORDER BY position ASC")
                self.ad_queue = [{'path': row['store_path'], 'next_interval': row['next_ad_interval']} for row in cursor.fetchall()]
                # Clear any song-tied ads map
                self.ads_before_song = {}
            else:
                # Build mapping of song_index -> list of ads (ordered by position)
                cursor.execute("SELECT track_id, store_path, play_before_song_index, position FROM ads WHERE play_before_song_index IS NOT NULL ORDER BY play_before_song_index ASC, position ASC")
                rows = cursor.fetchall()
                ads_map = {}
                for row in rows:
                    try:
                        idx = int(row['play_before_song_index'])
                    except Exception:
                        continue
                    # sqlite3.Row doesn't have .get(), so access safely
                    keys = row.keys()
                    track_id = row['track_id'] if 'track_id' in keys else None
                    position = row['position'] if 'position' in keys else None

                    # Normalize index: server may provide 1-based index. If idx is within 1..len(song_queue),
                    # treat it as 1-based and convert to 0-based. If it's already 0-based, keep it.
                    if self.song_queue:
                        max_index = len(self.song_queue) - 1
                        # Prefer 0-based index if it fits in the current queue.
                        # If value doesn't fit 0-based but is within 1..len, treat as 1-based and convert.
                        if idx >= 0 and idx <= max_index:
                            norm_idx = idx
                        elif idx >= 1 and idx <= len(self.song_queue):
                            norm_idx = idx - 1
                        else:
                            norm_idx = idx
                        # Only include if within playlist range
                        if norm_idx < 0 or norm_idx > max_index:
                            # Skip ads that reference out-of-range song index
                            continue
                    else:
                        norm_idx = idx

                    ad_item = {'path': row['store_path'], 'track_id': track_id, 'position': position}
                    ads_map.setdefault(norm_idx, []).append(ad_item)
                self.ads_before_song = ads_map
                # Keep ad_queue empty for interval-based playback
                self.ad_queue = []
            
            # Count ads: either interval-based ad_queue or song-tied ads in ads_before_song
            if self.ads_override_to_song:
                ads_count = len(self.ad_queue)
            else:
                ads_count = sum(len(v) for v in self.ads_before_song.values()) if self.ads_before_song else 0
            print(f"Loaded {len(self.song_queue)} songs and {ads_count} ads.")
            
        except Exception as e:
            print(f"Error loading queues: {e}")
        finally:
            conn.close()

    def attempt_resume_from_db(self):
        """Check DB for last played song and resume if appropriate."""
        conn = self.get_db_connection()
        if not conn: return

        try:
            cursor = conn.cursor()
            # Get the very last song log
            cursor.execute("SELECT * FROM song_logs ORDER BY id DESC LIMIT 1")
            last_log = cursor.fetchone()
            
            if last_log:
                track_id = last_log['song_track_id']
                duration_played = last_log['duration_played']
                total_duration = last_log['total_duration']
                is_complete = last_log['is_complete']
                log_id = last_log['id']
                
                # Find this song in our queue
                matched_index = -1
                target_filename = f"{track_id}.mp3"
                for i, path in enumerate(self.song_queue):
                    if os.path.basename(path) == target_filename:
                         matched_index = i
                         break
                
                if matched_index != -1:
                    # If DB doesn't have a reliable total_duration (0 or NULL),
                    # try to probe the file for its duration so we can make a
                    # proper resume decision. If probing fails, permit resume
                    # when a sensible duration_played exists (>1s).
                    probed_total = None
                    # If DB total_duration is missing or tiny, probe the file directly.
                    try:
                        needs_probe = False
                        try:
                            needs_probe = (not total_duration) or (float(total_duration) <= 1)
                        except Exception:
                            needs_probe = True

                        if needs_probe:
                            file_path = self.song_queue[matched_index]
                            try:
                                probed_total = self.get_duration_vlc(file_path)
                                if probed_total and probed_total > 0:
                                    total_duration = probed_total
                                    # Update DB so future restarts have total_duration
                                    try:
                                        cursor.execute('UPDATE song_logs SET total_duration = ? WHERE id = ?', (total_duration, log_id))
                                        conn.commit()
                                    except Exception:
                                        pass
                            except Exception:
                                probed_total = None
                    except Exception:
                        probed_total = None

                    try:
                        if total_duration and float(total_duration) > 1:
                            can_resume = (not is_complete) and (duration_played is not None) and (0 < float(duration_played) < float(total_duration) - 1)
                        else:
                            # No reliable total duration; allow resume if saved time > 1s
                            can_resume = (not is_complete) and (duration_played is not None) and (float(duration_played) > 1)
                    except Exception:
                        can_resume = (not is_complete) and (duration_played and duration_played > 1)

                    if can_resume:
                        # Resume functionality
                        print(f"Found incomplete song log. Resuming {track_id} from {duration_played}s")
                        self.current_song_index = matched_index
                        self.saved_song_time = duration_played
                        self.current_log_id = log_id # Reuse log ID to continue updating it
                        try:
                            self.current_song_duration = float(total_duration) if total_duration else 0
                        except Exception:
                            self.current_song_duration = 0
                    else:
                        # Song was finished (or nearly), start NEXT song
                        print(f"Last song {track_id} was complete. Starting next song.")
                        self.current_song_index = matched_index + 1
                        self.saved_song_time = 0
                        self.current_log_id = None # Start new log
                else:
                    print("Last played song not found in current queue. Starting from beginning.")
                    self.current_song_index = 0
            else:
                 print("No play history found. Starting from beginning.")

        except Exception as e:
            print(f"Error checking resume state: {e}")
        finally:
            conn.close()

        # --- Resume Ad State ---
        # For interval-based ads (ads_override_to_song == True) try to resume
        # ad sequence from the next ad after the last one logged in ad_logs.
        if self.ads_override_to_song and self.ad_queue:
            conn = self.get_db_connection()
            if conn:
                try:
                    cursor = conn.cursor()
                    cursor.execute("SELECT ad_track_id FROM ad_logs WHERE is_played=1 ORDER BY id DESC LIMIT 1")
                    row = cursor.fetchone()
                    if row:
                        last_ad_track = row['ad_track_id']
                        # Find matching ad in current ad_queue by filename (track id)
                        matched_idx = -1
                        for i, a in enumerate(self.ad_queue):
                            try:
                                fname = os.path.splitext(os.path.basename(a.get('path') or ''))[0]
                                if fname == last_ad_track:
                                    matched_idx = i
                                    break
                            except Exception:
                                continue

                        if matched_idx != -1:
                            # Set next ad index to the item after the matched one
                            self.current_ad_index = matched_idx + 1
                            if self.current_ad_index >= len(self.ad_queue):
                                self.current_ad_index = 0
                            print(f"Resuming ads from next ad after last played: index {self.current_ad_index}")
                except Exception:
                    pass
                finally:
                    conn.close()

    def play_audio_file(self, path):
        """Load and play an audio file using pygame.mixer."""
        # If the final path is missing but a .pending exists, try to finalize it now
        if not os.path.exists(path):
            pending = path + '.pending'
            try:
                if os.path.exists(pending):
                    # Only move pending into place if it's safe (no .playing marker)
                    try:
                        if not os.path.exists(path + '.playing'):
                            os.replace(pending, path)
                            if os.path.exists(path):
                                if MUTAGEN_AVAILABLE:
                                    try:
                                        audio = MP3(path)
                                    except Exception:
                                        pass
                                print(f"Finalized pending file: {path}")
                        else:
                            # file marked as playing (odd since final missing). Skip finalize.
                            pass
                    except Exception:
                        try:
                            os.rename(pending, path)
                        except Exception:
                            pass
            except Exception:
                pass

        if not os.path.exists(path):
            print(f"File not found: {path}")
            return False
        
        try:
            # Basic validation: ensure file isn't tiny/truncated
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0

            if size < 2048:
                print(f"File looks too small or truncated ({size} bytes): {path}")
                # Try auto-repair: re-sync and re-download corrupted/short files then retry once
                if self.attempt_auto_fix(path):
                    # Re-evaluate size
                    try:
                        size = os.path.getsize(path)
                    except OSError:
                        size = 0
                    if size >= 2048:
                        print(f"Auto-fix succeeded, retrying playback: {path}")
                    else:
                        return False
                else:
                    return False

            # Optional: try to get duration via Mutagen if available; if invalid, skip
            if MUTAGEN_AVAILABLE and path.lower().endswith('.mp3'):
                try:
                    audio = MP3(path)
                    if not audio or not hasattr(audio.info, 'length') or audio.info.length <= 0:
                        print(f"Mutagen reports invalid MP3 file: {path}")
                        # Try auto-repair once
                        if self.attempt_auto_fix(path):
                            try:
                                audio = MP3(path)
                                if audio and hasattr(audio.info, 'length') and audio.info.length > 0:
                                    pass
                                else:
                                    return False
                            except Exception:
                                return False
                        else:
                            return False
                except Exception:
                    # If mutagen fails, continue to attempt playback but log
                    print(f"Mutagen failed to validate {path}; attempting to play anyway.")

            pygame.mixer.music.load(path)
            # Apply per-layer volume (convert dB -> linear 0.0-1.0)
            try:
                vol_db = 0.0
                # Determine which volume to apply based on active_layer and announcement flag
                if getattr(self, 'active_layer', None) == 'SONG':
                    vol_db = getattr(self, 'song_volume_db', 0.0)
                elif getattr(self, 'active_layer', None) == 'AD':
                    # Announcements are played using AD layer but should use announcement volume
                    if getattr(self, 'announcement_playing', False):
                        vol_db = getattr(self, 'announcement_volume_db', getattr(self, 'ad_volume_db', 0.0))
                    else:
                        vol_db = getattr(self, 'ad_volume_db', 0.0)
                else:
                    # Default fallback
                    vol_db = getattr(self, 'song_volume_db', 0.0)
                vol = self._db_to_linear(vol_db)
                try:
                    pygame.mixer.music.set_volume(vol)
                    print(f"[VOL] Applied pygame volume: layer={getattr(self,'active_layer',None)} announcement={getattr(self,'announcement_playing',False)} db={vol_db} linear={vol}")
                except Exception:
                    try:
                        print(f"[VOL] Failed to set pygame volume: db={vol_db} linear={vol}")
                    except Exception:
                        pass
            except Exception:
                pass

            pygame.mixer.music.play()
            # Create a small marker file to indicate this file is currently playing.
            try:
                marker = path + '.playing'
                with open(marker, 'w') as m:
                    m.write(str(os.getpid()))
            except Exception:
                pass
            self.current_start_time = time.time()
            return True
        except Exception as e:
            # If mpg123/lib decoder errors are encountered, try auto-fix then retry once
            err = str(e)
            print(f"Error playing {path}: {e}")
            if 'mpg123' in err.lower() or 'failed to find valid mpeg' in err.lower() or 'giving up searching valid mpeg' in err.lower():
                print("Detected mpg123 decoding error — attempting auto-repair and retry...")
                if self.attempt_auto_fix(path):
                    try:
                        pygame.mixer.music.load(path)
                        pygame.mixer.music.play()
                        self.current_start_time = time.time()
                        return True
                    except Exception as e2:
                        print(f"Retry after auto-fix failed: {e2}")
            return False

    def play_announcement_duck(self, source):
        """Play a short announcement without stopping the current song by ducking the song volume.

        This spawns a background thread which:
        - fades down the pygame music volume
        - plays the announcement via a separate mixer Channel using pygame.mixer.Sound
        - cleans up temp announcement file if needed
        - fades the music volume back up

        Returns True if the announcement was scheduled to play (thread started), False otherwise.
        """
        if source is None:
            return False

        source_path = source if isinstance(source, str) else None
        source_sound = source if isinstance(source, pygame.mixer.Sound) else None

        if source_path and not os.path.exists(source_path):
            return False

        def _worker():
            try:
                self.announcement_playing = True

                # Use pre-generated in-memory Sound when available, else load from path.
                try:
                    snd = source_sound if source_sound is not None else pygame.mixer.Sound(source_path)
                except Exception:
                    self.announcement_playing = False
                    return

                # Reserve a channel
                channel = pygame.mixer.find_channel()
                if channel is None:
                    try:
                        pygame.mixer.set_num_channels(pygame.mixer.get_num_channels() + 1)
                        channel = pygame.mixer.find_channel()
                    except Exception:
                        channel = None

                # Compute fade parameters
                try:
                    orig_db = float(getattr(self, 'song_volume_db', 0.0))
                except Exception:
                    orig_db = 0.0
                try:
                    duck_db = float(getattr(self, 'announcement_duck_db', -12.0))
                except Exception:
                    duck_db = -12.0

                try:
                    fade_seconds = float(getattr(self, 'announcement_fade_seconds', 2.0))
                except Exception:
                    fade_seconds = 2.0

                orig_lin = self._db_to_linear(orig_db)
                target_lin = self._db_to_linear(orig_db + duck_db)

                # Fade down smoothly over `fade_seconds` (default 2s)
                try:
                    step_delay = 0.05
                    steps = max(3, int(fade_seconds / step_delay))
                    delay = fade_seconds / steps
                    for i in range(1, steps + 1):
                        v = orig_lin + (target_lin - orig_lin) * (i / steps)
                        try:
                            pygame.mixer.music.set_volume(v)
                        except Exception:
                            pass
                        time.sleep(delay)
                except Exception:
                    pass

                # Play announcement
                try:
                    if channel:
                        channel.play(snd)
                    else:
                        # No channel available, play unconditionally (may interrupt)
                        snd.play()
                except Exception:
                    pass

                # Wait for announcement to finish
                try:
                    busy = True
                    while True:
                        if channel:
                            busy = channel.get_busy()
                        else:
                            # If no channel, poll a short time then break
                            break
                        if not busy:
                            break
                        time.sleep(0.1)
                except Exception:
                    pass

                # Don't cleanup temp announcement file - we'll reuse it for repeat announcements
                # It will be cleaned up when the song changes or playback stops

                # Fade up to original
                try:
                    for i in range(1, steps + 1):
                        v = target_lin + (orig_lin - target_lin) * (i / steps)
                        try:
                            pygame.mixer.music.set_volume(v)
                        except Exception:
                            pass
                        time.sleep(delay)
                except Exception:
                    pass

                # Final cleanup flags and reschedule for next interval
                try:
                    # Don't clear announcement_pending - we'll reuse it for the next interval
                    # Reschedule announcement for next interval
                    if self.station_name_play_after_second:
                        self.next_station_announce_time = time.time() + float(self.station_name_play_after_second)
                except Exception:
                    pass
            finally:
                try:
                    self.announcement_playing = False
                except Exception:
                    pass

        try:
            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            return True
        except Exception:
            return False

    def play_announcement_with_jingles(self, announcement_source, jingle_path):
        """Play a jingle before and after the station announcement while ducking the music.

        This mirrors `play_announcement_duck` but plays `jingle_path`, then
        `announcement_path`, then `jingle_path` again on the same channel.
        """
        if announcement_source is None:
            return False
        if not jingle_path or not os.path.exists(jingle_path):
            # Fallback to regular duck if jingle missing
            return self.play_announcement_duck(announcement_source)

        ann_path = announcement_source if isinstance(announcement_source, str) else None
        ann_sound = announcement_source if isinstance(announcement_source, pygame.mixer.Sound) else None

        if ann_path and not os.path.exists(ann_path):
            return False

        def _worker():
            try:
                self.announcement_playing = True

                # Try loading announcement and jingle as Sound
                try:
                    ann_snd = ann_sound if ann_sound is not None else pygame.mixer.Sound(ann_path)
                except Exception:
                    self.announcement_playing = False
                    return
                try:
                    jingle_snd = pygame.mixer.Sound(jingle_path)
                except Exception:
                    # If jingle cannot be loaded, fallback to announcement-only duck
                    try:
                        channel = pygame.mixer.find_channel()
                        if channel is None:
                            pygame.mixer.set_num_channels(pygame.mixer.get_num_channels() + 1)
                            channel = pygame.mixer.find_channel()
                    except Exception:
                        channel = None

                    # reuse announcement logic
                    if channel:
                        channel.play(ann_snd)
                        while channel.get_busy():
                            time.sleep(0.1)
                    else:
                        ann_snd.play()
                        time.sleep(0.1)
                    return

                # Reserve a channel
                channel = pygame.mixer.find_channel()
                if channel is None:
                    try:
                        pygame.mixer.set_num_channels(pygame.mixer.get_num_channels() + 1)
                        channel = pygame.mixer.find_channel()
                    except Exception:
                        channel = None

                # Compute fade parameters
                try:
                    orig_db = float(getattr(self, 'song_volume_db', 0.0))
                except Exception:
                    orig_db = 0.0
                try:
                    duck_db = float(getattr(self, 'announcement_duck_db', -12.0))
                except Exception:
                    duck_db = -12.0

                try:
                    fade_seconds = float(getattr(self, 'announcement_fade_seconds', 2.0))
                except Exception:
                    fade_seconds = 2.0

                orig_lin = self._db_to_linear(orig_db)
                target_lin = self._db_to_linear(orig_db + duck_db)

                # Fade down smoothly
                try:
                    step_delay = 0.05
                    steps = max(3, int(fade_seconds / step_delay))
                    delay = fade_seconds / steps
                    for i in range(1, steps + 1):
                        v = orig_lin + (target_lin - orig_lin) * (i / steps)
                        try:
                            pygame.mixer.music.set_volume(v)
                        except Exception:
                            pass
                        time.sleep(delay)
                except Exception:
                    pass

                # Play pre-jingle
                try:
                    if channel:
                        channel.play(jingle_snd)
                    else:
                        jingle_snd.play()
                except Exception:
                    pass

                # Wait for jingle to finish
                try:
                    if channel:
                        while channel.get_busy():
                            time.sleep(0.1)
                    else:
                        # best-effort sleep for small files
                        time.sleep(max(0.5, jingle_snd.get_length()))
                except Exception:
                    pass

                # Play announcement
                try:
                    if channel:
                        channel.play(ann_snd)
                        while channel.get_busy():
                            time.sleep(0.1)
                    else:
                        ann_snd.play()
                        time.sleep(max(0.5, ann_snd.get_length()))
                except Exception:
                    pass

                # Play post-jingle
                try:
                    if channel:
                        channel.play(jingle_snd)
                        while channel.get_busy():
                            time.sleep(0.1)
                    else:
                        jingle_snd.play()
                        time.sleep(max(0.5, jingle_snd.get_length()))
                except Exception:
                    pass

                # Fade up to original
                try:
                    for i in range(1, steps + 1):
                        v = target_lin + (orig_lin - target_lin) * (i / steps)
                        try:
                            pygame.mixer.music.set_volume(v)
                        except Exception:
                            pass
                        time.sleep(delay)
                except Exception:
                    pass

                # Reschedule next announcement
                try:
                    if self.station_name_play_after_second:
                        self.next_station_announce_time = time.time() + float(self.station_name_play_after_second)
                except Exception:
                    pass
            finally:
                try:
                    self.announcement_playing = False
                except Exception:
                    pass

        try:
            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            return True
        except Exception:
            return False

    def attempt_auto_fix(self, path, max_sync_runs=2):
        """
        Attempt to auto-fix corrupted/invalid media by running the device sync
        process (which validates and downloads media). Runs sync twice to ensure
        corrupted DB entries are removed then files are re-downloaded.

        Returns True if the file looks valid after the attempt.
        """
        try:
            # Use the same Python interpreter
            py = sys.executable or 'python'
            script = os.path.join(os.path.dirname(__file__), 'main.py')

            for run in range(max_sync_runs):
                try:
                    print(f"Auto-fix: running sync (pass {run+1}/{max_sync_runs})...")
                    # Run as a subprocess and wait (silent)
                    p = subprocess.run([py, script, '--sync'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
                    if p.returncode != 0:
                        print(f"Auto-fix: sync returned code {p.returncode}")
                except subprocess.TimeoutExpired:
                    print("Auto-fix: sync timed out")
                # Small pause between runs
                time.sleep(1)

                # After a sync pass, check if file exists and has reasonable size
                try:
                    if os.path.exists(path) and os.path.getsize(path) > 2048:
                        # Quick Mutagen check if available
                        if MUTAGEN_AVAILABLE and path.lower().endswith('.mp3'):
                            try:
                                audio = MP3(path)
                                if audio and hasattr(audio.info, 'length') and audio.info.length > 0:
                                    return True
                                else:
                                    continue
                            except Exception:
                                continue
                        else:
                            return True
                except OSError:
                    continue

            return False
        except Exception as ex:
            print(f"Auto-fix unexpected error: {ex}")
            return False

    def create_station_announcement(self, location_text):
        """
        Best-effort creation of a Gujarati TTS announcement wav file for `location_text`.
        Uses `espeak` (espeak-ng) if available. Returns path to generated wav file or None.
        """
        try:
            # Treat common placeholders as absent so we don't generate announcements for them
            if not location_text:
                return None
            try:
                if isinstance(location_text, str) and location_text.strip().upper() in ('N/A', 'NA', 'NONE', 'NULL', '-'):
                    return None
            except Exception:
                pass
            # Normalize filename (deterministic per-location, no timestamp)
            safe = ''.join(c if c.isalnum() or c in (' ', '_', '-') else '_' for c in location_text).strip()
            safe = safe.replace(' ', '_')[:120]
            outdir = os.path.join(os.path.dirname(__file__), 'media', 'announcements')
            try:
                os.makedirs(outdir, exist_ok=True)
            except Exception:
                pass

            basepath = os.path.join(outdir, f'announce_{safe}')
            # If file already exists (prefer mp3 then wav), reuse it
            for ext in ('.mp3', '.wav'):
                path = basepath + ext
                try:
                    if os.path.exists(path) and os.path.getsize(path) > 100:
                        return path
                except Exception:
                    pass

            # Reload runtime config prefix so changes are picked up
            prefix = None
            postfix = None
            try:
                prefix, postfix = self._load_announcement_affixes()
            except Exception:
                prefix = getattr(self, 'pre_fix_announcement', None)
                postfix = getattr(self, 'post_fix_announcement', None)

            # Attempt to translate the location name to Gujarati if a translator is available
            announce_subject = None
            try:
                try:
                    from googletrans import Translator
                    tr = Translator()
                    translated = tr.translate(location_text, dest='gu')
                    announce_subject = translated.text if translated and translated.text else None
                    print(f"[ANN] Translated '{location_text}' -> '{announce_subject}'")
                except Exception:
                    announce_subject = None
            except Exception:
                announce_subject = None

            # Build the final announcement text in Gujarati.
            try:
                final_text = self._compose_announcement_text(
                    location_text,
                    translated_location=announce_subject,
                    pre=prefix,
                    post=postfix
                )
            except Exception:
                final_text = f"આગળનું સ્ટેશન: {location_text}"

            # 1) Prefer system espeak if available (creates .wav)
            try:
                import shutil
                espeak_bin = shutil.which('espeak') or shutil.which('espeak-ng')
                wavpath = basepath + '.wav'
                espeak_text = self._espeak_pause_text(final_text)
                if espeak_bin:
                    # Try Gujarati voice first (speak final_text)
                    cmd = [espeak_bin, '-v', 'gu', '-w', wavpath, espeak_text]
                    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
                    if p.returncode == 0 and os.path.exists(wavpath) and os.path.getsize(wavpath) > 100:
                        try:
                            self.announcement_prefix_used = prefix
                            self.announcement_postfix_used = postfix
                        except Exception:
                            pass
                        print(f"[ANN] Created announcement with espeak: {wavpath}")
                        return wavpath
                    # Fallback to English
                    cmd2 = [espeak_bin, '-v', 'en', '-w', wavpath, espeak_text]
                    p2 = subprocess.run(cmd2, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
                    if p2.returncode == 0 and os.path.exists(wavpath) and os.path.getsize(wavpath) > 100:
                        try:
                            self.announcement_prefix_used = prefix
                            self.announcement_postfix_used = postfix
                        except Exception:
                            pass
                        print(f"[ANN] Created announcement with espeak (en): {wavpath}")
                        return wavpath
            except Exception:
                pass

            # 2) gTTS fallback (creates .mp3)
            try:
                from pydub import AudioSegment, effects
                wavpath = basepath + '.wav'
                for lang in ('gu', 'en'):
                    try:
                        audio = self._build_gtts_audio_with_comma_pause(final_text, lang, AudioSegment, effects)
                        audio.export(wavpath, format='wav')
                        try:
                            self.announcement_prefix_used = prefix
                            self.announcement_postfix_used = postfix
                        except Exception:
                            pass
                        print(f"[ANN] Created announcement with gTTS (processed, comma pause): {wavpath}")
                        return wavpath
                    except Exception:
                        continue
            except Exception:
                pass

            # Last fallback: raw gTTS mp3 without processing.
            try:
                from gtts import gTTS
                mp3path = basepath + '.mp3'
                raw_text = self._espeak_pause_text(final_text)
                for lang in ('gu', 'en'):
                    try:
                        tts = gTTS(text=raw_text, lang=lang)
                        tts.save(mp3path)
                        if os.path.exists(mp3path) and os.path.getsize(mp3path) > 100:
                            try:
                                self.announcement_prefix_used = prefix
                                self.announcement_postfix_used = postfix
                            except Exception:
                                pass
                            print(f"[ANN] Created announcement with raw gTTS fallback: {mp3path}")
                            return mp3path
                    except Exception:
                        continue
            except Exception:
                pass

            print(f"[ANN] Failed to create announcement for: {location_text}")
            return None
        except Exception as ex:
            print(f"[ANN] Error creating announcement: {ex}")
            return None

    def generate_live_announcement_sound(self, location_text):
        """
        Generate in-memory TTS audio as pygame.Sound without creating temp files.
        Returns pygame.Sound on success, else None.
        """
        try:
            if not location_text:
                return None
            try:
                if isinstance(location_text, str) and location_text.strip().upper() in ('N/A', 'NA', 'NONE', 'NULL', '-'):
                    return None
            except Exception:
                pass

            # Build final text using configured prefix if available.
            try:
                prefix, postfix = self._load_announcement_affixes()
                final_text = self._compose_announcement_text(
                    location_text,
                    translated_location=None,
                    pre=prefix,
                    post=postfix
                )
            except Exception:
                final_text = f"આગળનું સ્ટેશન: {location_text}"
                prefix = None
                postfix = None

            # 1) Prefer gTTS for in-memory live TTS (network required).
            # gTTS produces MP3, so convert to WAV in memory for pygame Sound.
            gtts_last_error = None
            try:
                from gtts import gTTS
                try:
                    from pydub import AudioSegment
                    from pydub import effects
                except Exception:
                    AudioSegment = None
                    effects = None

                def _apply_live_audio_tweaks(audio_seg):
                    """Apply speed and gain tweaks for live TTS audio."""
                    return self._apply_announcement_audio_tweaks(audio_seg, effects)

                for lang in ('gu', 'en'):
                    try:
                        if AudioSegment is not None:
                            try:
                                audio = self._build_gtts_audio_with_comma_pause(final_text, lang, AudioSegment, effects)
                                wav_buf = io.BytesIO()
                                audio.export(wav_buf, format='wav')
                                wav_buf.seek(0)
                                snd = pygame.mixer.Sound(file=wav_buf)
                                try:
                                    self.announcement_prefix_used = prefix
                                    self.announcement_postfix_used = postfix
                                except Exception:
                                    pass
                                if not getattr(self, 'live_tts_gtts_ready_logged', False):
                                    print("[ANN] Live TTS engine detected: gTTS (in-memory)")
                                    self.live_tts_gtts_ready_logged = True
                                print(f"[ANN] Live in-memory TTS ready via gTTS with comma pause (lang={lang})")
                                return snd
                            except Exception:
                                pass

                        mp3_buf = io.BytesIO()
                        tts = gTTS(text=final_text, lang=lang)
                        tts.write_to_fp(mp3_buf)
                        mp3_buf.seek(0)

                        # Try direct MP3 decode first (works on some SDL_mixer builds).
                        try:
                            snd = pygame.mixer.Sound(file=io.BytesIO(mp3_buf.getvalue()))
                        except Exception:
                            snd = None

                        # If direct decode fails, try pydub conversion to WAV in memory.
                        if snd is None:
                            if AudioSegment is None:
                                raise RuntimeError("pydub not available for MP3->WAV conversion")
                            try:
                                mp3_buf.seek(0)
                                audio = AudioSegment.from_file(mp3_buf, format='mp3')
                                audio = _apply_live_audio_tweaks(audio)
                            except Exception as conv_ex:
                                raise RuntimeError(f"pydub/ffmpeg decode failed: {conv_ex}")
                            wav_buf = io.BytesIO()
                            audio.export(wav_buf, format='wav')
                            wav_buf.seek(0)
                            snd = pygame.mixer.Sound(file=wav_buf)
                        else:
                            # Even if direct MP3 decode works, prefer processed audio when pydub exists.
                            if AudioSegment is not None:
                                try:
                                    mp3_buf.seek(0)
                                    audio = AudioSegment.from_file(mp3_buf, format='mp3')
                                    audio = _apply_live_audio_tweaks(audio)
                                    wav_buf = io.BytesIO()
                                    audio.export(wav_buf, format='wav')
                                    wav_buf.seek(0)
                                    snd = pygame.mixer.Sound(file=wav_buf)
                                except Exception:
                                    pass

                        try:
                            self.announcement_prefix_used = prefix
                            self.announcement_postfix_used = postfix
                        except Exception:
                            pass
                        if not getattr(self, 'live_tts_gtts_ready_logged', False):
                            print("[ANN] Live TTS engine detected: gTTS (in-memory)")
                            self.live_tts_gtts_ready_logged = True
                        print(f"[ANN] Live in-memory TTS ready via gTTS (lang={lang})")
                        return snd
                    except Exception as gtts_lang_ex:
                        gtts_last_error = gtts_lang_ex
                        try:
                            print(f"[ANN] gTTS attempt failed (lang={lang}): {gtts_lang_ex}")
                        except Exception:
                            pass
                        # Try next language/fallback engine.
                        continue
            except Exception as gtts_import_ex:
                gtts_last_error = gtts_import_ex
                try:
                    print(f"[ANN] gTTS import/init failed: {gtts_import_ex}")
                except Exception:
                    pass

            if not getattr(self, 'live_tts_gtts_unavailable_logged', False):
                if gtts_last_error is not None:
                    print(f"[ANN] gTTS live in-memory path unavailable right now ({gtts_last_error}). Trying espeak/espeak-ng fallback.")
                else:
                    print("[ANN] gTTS live in-memory path unavailable right now. Trying espeak/espeak-ng fallback.")
                self.live_tts_gtts_unavailable_logged = True

            # 2) Fallback to espeak/espeak-ng in-memory stdout WAV.
            import shutil
            if not getattr(self, 'live_tts_checked', False):
                self.live_tts_engine = shutil.which('espeak') or shutil.which('espeak-ng')
                self.live_tts_checked = True
                if self.live_tts_engine and not self.live_tts_ready_logged:
                    print(f"[ANN] Live TTS fallback engine detected: {self.live_tts_engine}")
                    self.live_tts_ready_logged = True

            espeak_bin = getattr(self, 'live_tts_engine', None)
            if not espeak_bin:
                if not getattr(self, 'live_tts_unavailable_logged', False):
                    print("[ANN] Live TTS unavailable: espeak/espeak-ng not found in PATH. Falling back to file-based TTS.")
                    self.live_tts_unavailable_logged = True
                return None

            for lang in ('gu', 'en'):
                try:
                    cmd = [espeak_bin, '--stdout', '-v', lang, self._espeak_pause_text(final_text)]
                    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12)
                    if p.returncode == 0 and p.stdout and len(p.stdout) > 100:
                        try:
                            snd = None
                            # Try applying same live audio tweaks on espeak WAV when pydub exists.
                            try:
                                from pydub import AudioSegment
                                from pydub import effects
                                audio = AudioSegment.from_file(io.BytesIO(p.stdout), format='wav')
                                try:
                                    speed = float(getattr(self, 'announcement_speed', 1.0))
                                except Exception:
                                    speed = 1.0
                                if speed and speed > 1.0:
                                    try:
                                        audio = effects.speedup(audio, playback_speed=speed)
                                    except Exception:
                                        try:
                                            new_frame_rate = int(audio.frame_rate * speed)
                                            audio = audio._spawn(audio.raw_data, overrides={'frame_rate': new_frame_rate})
                                            audio = audio.set_frame_rate(44100)
                                        except Exception:
                                            pass
                                try:
                                    gain_db = float(getattr(self, 'announcement_gain_db', 0.0))
                                except Exception:
                                    gain_db = 0.0
                                if gain_db:
                                    try:
                                        audio = audio.apply_gain(gain_db)
                                    except Exception:
                                        try:
                                            audio = audio + gain_db
                                        except Exception:
                                            pass
                                wav_buf = io.BytesIO()
                                audio.export(wav_buf, format='wav')
                                wav_buf.seek(0)
                                snd = pygame.mixer.Sound(file=wav_buf)
                            except Exception:
                                snd = pygame.mixer.Sound(file=io.BytesIO(p.stdout))
                        except Exception as load_ex:
                            print(f"[ANN] Live TTS decode failed for lang={lang}: {load_ex}")
                            continue
                        try:
                            self.announcement_prefix_used = prefix
                            self.announcement_postfix_used = postfix
                        except Exception:
                            pass
                        print(f"[ANN] Live in-memory TTS ready via espeak (lang={lang})")
                        return snd
                except Exception:
                    continue

            print("[ANN] Live TTS generation failed for gTTS and espeak; falling back to file-based TTS.")
            return None
        except Exception:
            return None

    def _get_announcement_source_label(self, source=None):
        """Return a human-readable source label for logs."""
        try:
            if source is None:
                source = self.announcement_sound if self.announcement_sound is not None else self.announcement_pending
            if isinstance(source, pygame.mixer.Sound):
                return 'live-tts'
            if isinstance(source, str):
                if getattr(self, 'announcement_is_temp', False):
                    return 'temp-file'
                return 'persistent-file'
        except Exception:
            pass
        return getattr(self, 'announcement_source_type', 'unknown')

    def generate_temp_announcement(self, location_text):
        """
        Generate a temporary TTS announcement file (wav or mp3) and return its path.
        This does not persist files in media/announcements and the caller should
        remove the file when it's no longer needed.
        """
        try:
            if not location_text:
                return None
            try:
                if isinstance(location_text, str) and location_text.strip().upper() in ('N/A', 'NA', 'NONE', 'NULL', '-'):
                    return None
            except Exception:
                pass

            # Build final text using configured prefix if available
            try:
                # Reload runtime config so changes to device_config.json are picked up
                prefix = None
                postfix = None
                try:
                    prefix, postfix = self._load_announcement_affixes()
                except Exception:
                    prefix = getattr(self, 'pre_fix_announcement', None)
                    postfix = getattr(self, 'post_fix_announcement', None)

                final_text = self._compose_announcement_text(
                    location_text,
                    translated_location=None,
                    pre=prefix,
                    post=postfix
                )
            except Exception:
                final_text = f"આગળનું સ્ટેશન: {location_text}"

            import tempfile, shutil

            # Try espeak to write a temp wav
            try:
                espeak_bin = shutil.which('espeak') or shutil.which('espeak-ng')
                if espeak_bin:
                    tf = tempfile.NamedTemporaryFile(delete=False, suffix='.wav')
                    tf.close()
                    wavpath = tf.name
                    espeak_text = self._espeak_pause_text(final_text)
                    cmd = [espeak_bin, '-v', 'gu', '-w', wavpath, espeak_text]
                    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12)
                    if p.returncode == 0 and os.path.exists(wavpath) and os.path.getsize(wavpath) > 100:
                        try:
                            self.announcement_prefix_used = prefix
                            self.announcement_postfix_used = postfix
                        except Exception:
                            pass
                        return wavpath
                    # Fallback english
                    cmd2 = [espeak_bin, '-v', 'en', '-w', wavpath, espeak_text]
                    p2 = subprocess.run(cmd2, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12)
                    if p2.returncode == 0 and os.path.exists(wavpath) and os.path.getsize(wavpath) > 100:
                        try:
                            self.announcement_prefix_used = prefix
                            self.announcement_postfix_used = postfix
                        except Exception:
                            pass
                        return wavpath
                    # Cleanup if failed
                    try:
                        if os.path.exists(wavpath):
                            os.remove(wavpath)
                    except Exception:
                        pass
            except Exception:
                pass

            # Fallback: gTTS to temp mp3 (requires internet)
            try:
                from pydub import AudioSegment, effects
                tf_wav = tempfile.NamedTemporaryFile(delete=False, suffix='.wav')
                tf_wav.close()
                wavpath = tf_wav.name
                built = False
                for lang in ('gu', 'en'):
                    try:
                        audio = self._build_gtts_audio_with_comma_pause(final_text, lang, AudioSegment, effects)
                        audio.export(wavpath, format='wav')
                        built = True
                        break
                    except Exception:
                        continue

                if built and os.path.exists(wavpath) and os.path.getsize(wavpath) > 100:
                    try:
                        self.announcement_prefix_used = prefix
                        self.announcement_postfix_used = postfix
                    except Exception:
                        pass
                    return wavpath

                try:
                    if os.path.exists(wavpath):
                        os.remove(wavpath)
                except Exception:
                    pass
            except Exception:
                pass

            # Last fallback: raw gTTS mp3 temp file.
            try:
                from gtts import gTTS
                tf = tempfile.NamedTemporaryFile(delete=False, suffix='.mp3')
                tf.close()
                mp3path = tf.name
                raw_text = self._espeak_pause_text(final_text)
                for lang in ('gu', 'en'):
                    try:
                        tts = gTTS(text=raw_text, lang=lang)
                        tts.save(mp3path)
                        if os.path.exists(mp3path) and os.path.getsize(mp3path) > 100:
                            try:
                                self.announcement_prefix_used = prefix
                                self.announcement_postfix_used = postfix
                            except Exception:
                                pass
                            return mp3path
                    except Exception:
                        continue
                try:
                    if os.path.exists(mp3path):
                        os.remove(mp3path)
                except Exception:
                    pass
            except Exception:
                pass

            return None
        except Exception:
            return None

    def _remove_play_marker(self, path):
        """Remove the .playing marker for a path if present."""
        try:
            marker = path + '.playing'
            if os.path.exists(marker):
                os.remove(marker)
        except Exception:
            pass

    def start_song(self, resume=False):
        """Play current song, optionally resuming from saved time."""
        if not self.song_queue:
            # print("Song queue empty.") # Reduce spam if schedule loop keeps checking
            return

        if self.current_song_index >= len(self.song_queue):
            self.current_song_index = 0

        self.current_song_path = self.song_queue[self.current_song_index]
        # If requested to resume and the same song is already playing, do nothing.
        try:
            if resume and pygame.mixer.music.get_busy() and self.current_song_path and pygame.mixer.music.get_busy():
                # If mixer is busy and the currently loaded track matches, avoid restarting.
                # `pygame.mixer.music.get_pos()` may be used, but comparing paths is sufficient here.
                # If the mixer is busy but the loaded file differs, we proceed to restart.
                # Note: `self.current_song_path` contains the path we intend to play.
                # If the playing file equals this path, skip restart.
                # There is no direct API to get currently loaded file, so rely on marker file.
                try:
                    marker = self.current_song_path + '.playing'
                    if os.path.exists(marker):
                        return
                except Exception:
                    pass
        except Exception:
            pass
        self.active_layer = "SONG"
        
        print(f"{'Resuming' if resume else 'Playing'} Song: {self.current_song_path}")

        # If ads are scheduled to play before specific songs (ads_override_to_song == False),
        # and this is NOT a resume call (i.e. normal start), check for ads for this song index.
        if not resume and not self.ads_override_to_song:
            ads_for_index = self.ads_before_song.get(self.current_song_index)
            if ads_for_index:
                # Backup main ad queue and replace with the song-tied ads
                try:
                    self.ad_queue_backup = self.ad_queue.copy() if self.ad_queue else []
                except Exception:
                    self.ad_queue_backup = self.ad_queue
                self.ad_queue = [{'path': a['path'], 'next_interval': None} for a in ads_for_index]
                self.current_ad_index = 0
                self._ads_playing_for_song = True
                self._ads_playing_for_song_mode = 'before'
                # Remember the target song both by path and by index so we can
                # restore reliably even if the queue is rebuilt while ads play.
                self.pending_song_to_start = self.current_song_path
                try:
                    self.pending_song_index = int(self.current_song_index)
                except Exception:
                    self.pending_song_index = None
                print(f"Playing {len(self.ad_queue)} ad(s) before song index {self.current_song_index}")
                print(f"[DEBUG] pending_song_index={self.pending_song_index}, pending_song_to_start={self.pending_song_to_start}")
                # Trigger first ad; when ad(s) finish, run loop will call start_song(resume=True)
                self.trigger_ad()
                return

        # If we're resuming after a song-tied ad sequence, restore the original ad queue
        if resume and self._ads_playing_for_song:
            try:
                if self.ad_queue_backup is not None:
                    self.ad_queue = self.ad_queue_backup
            except Exception:
                pass
            self.ad_queue_backup = None
            self._ads_playing_for_song = False
            self.pending_song_to_start = None
        
        if self.play_audio_file(self.current_song_path):
            if resume and self.saved_song_time > 0:
                # Set playback position
                try:
                    pygame.mixer.music.set_pos(self.saved_song_time)
                    # Adjust start time to account for the resume position
                    self.current_start_time = time.time() - self.saved_song_time
                except pygame.error:
                    print("Warning: Could not set position, restarting song.")
                    self.current_start_time = time.time()

            # Logging Logic:
            if not self.current_log_id:
                # Extract track ID from path (filename without extension)
                filename = os.path.basename(self.current_song_path)
                track_id = os.path.splitext(filename)[0]

                # Get duration if not already known
                if self.current_song_duration == 0:
                    self.current_song_duration = self.get_duration_vlc(self.current_song_path)

                self.current_log_id = self._log_song_start(track_id, self.current_song_duration)
                self.last_log_update_time = time.time()
            # Schedule station name announcement for this song if enabled
            try:
                # Only schedule once per song. If announcement already exists or was scheduled
                # for this song, don't recreate it on resume.
                    if (self.announce_station_name and self.station_name_play_after_second and self.next_location and self.announcement_scheduled_for_song != self.current_song_index):
                    # Prepare announcement TTS (prefer temp generation so we don't persist in media/announcements).
                        # Load current runtime prefix to detect changes
                        try:
                            cur_prefix = None
                            cur_suffix = None
                            cfg_path = os.path.join(os.path.dirname(__file__), 'device_config.json')
                            if os.path.exists(cfg_path):
                                with open(cfg_path, 'r', encoding='utf-8') as cf:
                                    cobj = json.load(cf)
                                    cur_prefix = cobj.get('pre_fix_announcement')
                                    cur_suffix = cobj.get('post_fix_announcement')
                        except Exception:
                            cur_prefix = getattr(self, 'pre_fix_announcement', None)
                            cur_suffix = getattr(self, 'post_fix_announcement', None)

                        # If an announcement was already generated but with a different prefix, regenerate
                        try:
                            prefix_used = getattr(self, 'announcement_prefix_used', None)
                            suffix_used = getattr(self, 'announcement_postfix_used', None)
                        except Exception:
                            prefix_used = None
                            suffix_used = None

                        if ((self.announcement_pending or self.announcement_sound)
                                and ((prefix_used is not None and prefix_used != cur_prefix)
                                     or (suffix_used is not None and suffix_used != cur_suffix))):
                            # remove old temp file if it was a temp
                            try:
                                if self.announcement_is_temp and self.announcement_pending and os.path.exists(self.announcement_pending):
                                    os.remove(self.announcement_pending)
                            except Exception:
                                pass
                            self.announcement_pending = None
                            self.announcement_sound = None
                            self.announcement_source_type = 'none'
                            self.announcement_is_temp = False

                        if not self.announcement_pending and not self.announcement_sound:
                            live = self.generate_live_announcement_sound(self.next_location)
                            if live:
                                self.announcement_sound = live
                                self.announcement_pending = None
                                self.announcement_source_type = 'live-tts'
                                self.announcement_is_temp = False
                            else:
                                temp = self.generate_temp_announcement(self.next_location)
                                if temp:
                                    self.announcement_pending = temp
                                    self.announcement_sound = None
                                    self.announcement_source_type = 'temp-file'
                                    self.announcement_is_temp = True
                                else:
                                    # Fallback to persistent generation (legacy behavior)
                                    self.announcement_pending = self.create_station_announcement(self.next_location)
                                    self.announcement_sound = None
                                    self.announcement_source_type = 'persistent-file'
                                    self.announcement_is_temp = False

                    if self.announcement_pending or self.announcement_sound:
                        # Use wall-clock now so scheduling is relative to real time (handles resume offsets)
                        self.next_station_announce_time = time.time() + float(self.station_name_play_after_second)
                        self.announcement_played_for_song = None
                        self.announcement_playing = False
                        self.announcement_scheduled_for_song = int(self.current_song_index)
                    else:
                        print(f"[ANN] Announcement creation failed for '{self.next_location}'")
            except Exception:
                pass
        else:
            # File failed to play, skip to next
            print(f"Failed to play {self.current_song_path}, skipping to next song.")
            self.current_song_index += 1
            self.saved_song_time = 0
            if self.current_song_index < len(self.song_queue):
                self.start_song(resume=False)
            # Ensure marker removed for failed play
            try:
                if self.current_song_path:
                    self._remove_play_marker(self.current_song_path)
            except Exception:
                pass

    def play_next_song(self):
        # Mark previous song as complete if we have a log
        if self.current_log_id:
             self._update_song_log(self.current_log_id, self.current_song_duration, is_complete=True)
             self.current_log_id = None
             self.current_song_duration = 0

        # Remove .playing marker for previous song (if any)
        try:
            if self.current_song_path:
                self._remove_play_marker(self.current_song_path)
        except Exception:
            pass

        # Increment index
        print(f"[DEBUG] play_next_song: previous index={self.current_song_index}")
        self.current_song_index += 1
        print(f"[DEBUG] play_next_song: new index={self.current_song_index}")
        self.saved_song_time = 0
        
        # Clear announcement state for the new song and cleanup temp file
        try:
            if getattr(self, 'announcement_is_temp', False) and self.announcement_pending:
                try:
                    if os.path.exists(self.announcement_pending):
                        os.remove(self.announcement_pending)
                except Exception:
                    pass
                self.announcement_is_temp = False
        except Exception:
            pass
        
        self.announcement_scheduled_for_song = None
        self.announcement_played_for_song = None
        self.next_station_announce_time = None
        self.announcement_pending = None
        self.announcement_sound = None
        self.announcement_source_type = 'none'
        
        self.start_song(resume=False)

    def _check_and_update_queues(self):
        """
        Check if queues have been updated in the database.
        If changes detected, reload queues intelligently:
        - If currently playing media is still in the new queue, preserve playback position
        - If currently playing media is removed, continue to next item
        """
        try:
            # Get current snapshots from DB
            current_song_snapshot = self._get_queue_snapshot('songs')
            current_ad_snapshot = self._get_queue_snapshot('ads')
            
            # Check if song queue changed
            if current_song_snapshot != self.last_song_queue_snapshot:
                print("\n🔄 Song queue updated detected!")
                
                # Save current playback state if playing a song
                was_playing_song = (self.active_layer == "SONG" and 
                                   pygame.mixer.music.get_busy() and 
                                   self.current_song_path)
                
                if was_playing_song:
                    # Calculate current playback position
                    current_position = time.time() - self.current_start_time
                    print(f"   Current song at position: {current_position:.1f}s")
                
                # Reload song queue
                old_song_queue = self.song_queue.copy()
                self.load_queues()  # This reloads both queues
                
                # Check for Empty -> Non-Empty transition
                if not old_song_queue and self.song_queue:
                    print("   Queue populated from empty. Starting playback from beginning.")
                    self.current_song_index = 0
                    self.saved_song_time = 0
                    self.last_ad_time = time.time()
                    if self.active_layer != "LIVE" and self.active_layer != "IDLE":
                        self.start_song()

                # Check if currently playing song is still in the new queue
                if was_playing_song and self.current_song_path in self.song_queue:
                    # Find new index of the current song
                    new_index = self.song_queue.index(self.current_song_path)
                    print(f"   ✓ Current song found at new position {new_index}")
                    
                    # Update index and resume from same position
                    self.current_song_index = new_index
                    self.saved_song_time = time.time() - self.current_start_time
                    
                    # Restart the song from saved position
                    if self.active_layer != "LIVE" and self.active_layer != "IDLE":
                        pygame.mixer.music.stop()
                        self.start_song(resume=True)
                        print(f"   ↻ Resumed song from {self.saved_song_time:.1f}s")
                    
                elif was_playing_song:
                    # Current song was removed from queue
                    print(f"   ⚠ Current song removed from queue")
                    pygame.mixer.music.stop()
                    # Remove playing marker if present
                    try:
                        if self.current_song_path:
                            self._remove_play_marker(self.current_song_path)
                    except Exception:
                        pass
                    self.current_song_index = 0
                    self.saved_song_time = 0
                    if self.active_layer != "LIVE" and self.active_layer != "IDLE":
                         self.start_song()
                else:
                    # Not currently playing a song, just reset index if needed
                    if self.current_song_index >= len(self.song_queue) and len(self.song_queue) > 0:
                        self.current_song_index = 0
                
                # Update snapshot
                self.last_song_queue_snapshot = current_song_snapshot
                print("   Song queue reload complete.\n")
            
            # Check if ad queue changed
            if current_ad_snapshot != self.last_ad_queue_snapshot:
                print("\n🔄 Ad queue update detected!")
                
                # Save current playback state if playing an ad
                was_playing_ad = (self.active_layer == "AD" and 
                                 pygame.mixer.music.get_busy())
                
                if was_playing_ad:
                    # Get currently playing ad
                    current_ad_data = self.ad_queue[self.current_ad_index - 1] if self.current_ad_index > 0 else None
                    current_ad_path = current_ad_data['path'] if current_ad_data else None
                    current_position = time.time() - self.current_start_time
                    print(f"   Current ad at position: {current_position:.1f}s")
                
                # Reload queues
                self.load_queues()
                
                # Check if currently playing ad is still in the new queue
                new_ad_index = -1
                if was_playing_ad and current_ad_path:
                    for i, ad_data in enumerate(self.ad_queue):
                        if ad_data['path'] == current_ad_path:
                            new_ad_index = i
                            break

                if was_playing_ad and current_ad_path and new_ad_index != -1:
                    print(f"   ✓ Current ad found in new queue")
                    self.current_ad_index = new_ad_index + 1
                elif was_playing_ad:
                    # Current ad was removed, skip to next
                    print(f"   ⚠ Current ad removed from queue")
                    pygame.mixer.music.stop()
                    self.current_ad_index = 0
                    self.last_ad_time = time.time()
                    if self.active_layer != "LIVE" and self.active_layer != "IDLE":
                         self.start_song(resume=True)
                else:
                    if self.current_ad_index >= len(self.ad_queue):
                        self.current_ad_index = 0
                
                # Update snapshot
                self.last_ad_queue_snapshot = current_ad_snapshot
                print("   Ad queue reload complete.\n")

        except Exception as e:
            print(f"Error in _check_and_update_queues: {e}")
            import traceback
            traceback.print_exc()
    
    def trigger_ad(self):
        """Save song state and play ad."""
        if not self.ad_queue:
            return

        # SAVE SONG STATE
        if self.active_layer == "SONG" and pygame.mixer.music.get_busy():
            # Calculate elapsed time
            self.saved_song_time = time.time() - self.current_start_time
            print(f"Interrupted Song at {self.saved_song_time:.1f}s")
        # Stop song playback and remove marker so sync won't try to replace while stopped
        if self.active_layer == "SONG":
            try:
                if self.current_song_path:
                    self._remove_play_marker(self.current_song_path)
            except Exception:
                pass

        pygame.mixer.music.stop()

        if self.current_ad_index >= len(self.ad_queue):
            self.current_ad_index = 0

        ad_data = self.ad_queue[self.current_ad_index]
        ad_path = ad_data['path']
        
        # UPDATE Dynamic Interval for the NEXT ad
        self.current_dynamic_interval = ad_data['next_interval']
        print(f"   -> Next ad will play in {self.current_dynamic_interval}s" if self.current_dynamic_interval else "   -> Next ad will use default interval")

        self.active_layer = "AD"
        self.current_ad_index += 1
        
        print(f"Playing Ad: {ad_path}")
        self.play_audio_file(ad_path)

        # Log Ad Play
        ad_filename = os.path.basename(ad_path)
        ad_track_id = os.path.splitext(ad_filename)[0]
        ad_log_id = self._log_ad_play(ad_track_id, self.current_ad_index)
        # Do not send log per-ad immediately. Unsynced ad logs will be
        # collected and batch-sent by `_sync_unsent_ad_logs` to `/api/logs`.
        # current_ad_log_id is set in _log_ad_play; ensure it's tracked
        try:
            self.current_ad_log_id = ad_log_id
        except Exception:
            pass
        return

    def start_live_stream(self):
        """Starts the live stream using VLC."""
        if not self.live_url:
            print("No live URL configured.")
            return

        print(f"Starting Live Stream: {self.live_url}")
        if not VLC_AVAILABLE or not self.vlc_player:
            print("Live stream unavailable: VLC/libvlc not installed or failed to initialize.")
            return

        try:
            # Create media
            media = self.vlc_instance.media_new(self.live_url)
            self.vlc_player.set_media(media)
            # Play
            self.vlc_player.play()
            self.active_layer = "LIVE"
            # Apply stream volume (dB -> linear -> 0-100 for VLC)
            try:
                vol_db = getattr(self, 'stream_volume_db', 0.0)
                vol_lin = self._db_to_linear(vol_db)
                vol_pct = int(max(0, min(100, round(vol_lin * 100))))
                try:
                    # libVLC expects integer 0..100 (or higher on some builds)
                    self.vlc_player.audio_set_volume(vol_pct)
                    try:
                        print(f"[VOL] Applied VLC stream volume: db={vol_db} linear={vol_lin} pct={vol_pct}")
                    except Exception:
                        pass
                except Exception:
                    pass
            except Exception:
                pass
        except Exception as e:
            print(f"Failed to start live stream: {e}")

    def stop_live_stream(self):
        """Stops the live stream."""
        if self.vlc_player and hasattr(self.vlc_player, 'is_playing') and self.vlc_player.is_playing():
            try:
                print("Stopping Live Stream...")
                self.vlc_player.stop()
            except Exception:
                pass

    def _is_time_in_slots(self, current_time, slots):
        """
        Helper to check if a specific time falls into any of the Time Slots.
        
        Args:
            current_time (datetime.time): The time to check.
            slots (list): List of dicts with 'start' and 'end' keys (HH:MM format).
            
        Returns:
            bool: True if inside any slot, False otherwise.
        """
        if not slots:
            return True # If no slots defined, assume all day is valid

        for slot in slots:
            try:
                start_str = slot.get('start')
                end_str = slot.get('end')
                
                if not start_str or not end_str:
                    continue
                    
                start_time = dt.strptime(start_str, "%H:%M").time()
                end_time = dt.strptime(end_str, "%H:%M").time()
                
                # Handle overnight slots (e.g. 23:00 to 02:00)
                if start_time <= end_time:
                    if start_time <= current_time <= end_time:
                        return True
                else:
                    if current_time >= start_time or current_time <= end_time:
                        return True
            except ValueError:
                print(f"Invalid time slot format: {slot}")
                continue
                
        return False

    def _is_exception_date(self, current_date, exceptions):
        """
        Helper to check if today is an exception date (no playback).
        
        Args:
            current_date (datetime.date): The date to check.
            exceptions (list): List of date strings in 'YYYY-MM-DD' format.
            
        Returns:
            bool: True if today is an exception date.
        """
        date_str = current_date.strftime("%Y-%m-%d")
        return date_str in exceptions

    def is_schedule_active(self, current_dt):
        """
        Verifies if the schedule validates playback for the current datetime.
        Checks:
        1. Date Range (Start Date - End Date)
        2. Exception Dates
        3. Time Slots
        
        Args:
            current_dt (datetime): Current Date and Time
            
        Returns:
            bool: True if playback is allowed, False otherwise.
        """
        # 1. Check Date Range
        if self.start_date:
            try:
                s_date = dt.strptime(self.start_date, "%Y-%m-%d").date()
                if current_dt.date() < s_date:
                    # print("Schedule not yet active (Start Date).")
                    return False
            except ValueError:
                pass # Ignore malformed dates
                
        if self.end_date:
            try:
                e_date = dt.strptime(self.end_date, "%Y-%m-%d").date()
                if current_dt.date() > e_date:
                    # print("Schedule expired (End Date).")
                    return False
            except ValueError:
                pass

        # 2. Check Exception Dates
        if self._is_exception_date(current_dt.date(), self.exception_dates):
            # print("Today is an exception date. Playback disabled.")
            return False

        # 3. Check Time Slots
        if not self._is_time_in_slots(current_dt.time(), self.time_slots):
            # print("Current time is not within active time slots.")
            return False

        return True

    def should_play_live(self, current_dt):
        """
        Verifies if the Live Stream should be playing right now based on start/end times.
        
        Args:
            current_dt (datetime): Current Date and Time
            
        Returns:
            bool: True if within live stream window.
        """
        if not self.live_url:
            return False

        if not self.live_start_time or not self.live_end_time:
            # Fallback to manual flag if no times set
            return self.is_live_flag

        try:
            # Format expected: ISO 8601 or similar that can be parsed
            # Ideally "YYYY-MM-DD HH:MM:SS" or similar
            # If the user input is just Time or partial date, we might need robust parsing.
            # Assuming full datetime string from server/DB for now.
            
            # Using fromisoformat or strptime based on what server sends.
            # If server sends "YYYY-MM-DDTHH:MM:SS", fromisoformat works.
            # If server sends "YYYY-MM-DD HH:MM:SS", strptime works.
            # Let's try ISO first.
            l_start = dt.fromisoformat(self.live_start_time)
            l_end = dt.fromisoformat(self.live_end_time)
            
            # If start and end are naive, assume local time (same as current_dt)
            # If aware, ensure current_dt is also aware or convert.
            # For simplicity, assuming system local time for everything.
            
            return l_start <= current_dt <= l_end
            
        except ValueError:
            # Try alternative format if ISO fails (e.g. space separator)
            try:
                l_start = dt.strptime(self.live_start_time, "%Y-%m-%d %H:%M:%S")
                l_end = dt.strptime(self.live_end_time, "%Y-%m-%d %H:%M:%S")
                return l_start <= current_dt <= l_end
            except ValueError:
                # print(f"Error parsing live stream times: {self.live_start_time} - {self.live_end_time}")
                return False

    def run(self):
        print("Starting Media Player (PyGame + VLC)...")
        
        try:
            while self._running:
                time.sleep(0.3)
                # Keep backup DB fresh and recover quickly from runtime DB deletion.
                self._maintain_db_backup()
                self.refresh_config()
                current_time = time.time()
                current_dt = dt.now()

                # --- PRIORITY 1: LIVE STREAM ---
                # Check directly if we should play live (based on live url + times)
                # This overrides normal schedule (e.g. can play live event late at night outside normal slots)
                should_live = self.should_play_live(current_dt)

                if should_live:
                    if self.active_layer != "LIVE":
                        print("🔴 LIVE MODE ENABLED (Time Window / Flag Match)")
                        
                        # 1. Pause/Stop current Pygame playback (Song or Ad)
                        if pygame.mixer.music.get_busy():
                            if self.active_layer == "SONG":
                                self.saved_song_time = time.time() - self.current_start_time
                                print(f"   Paused Song at {self.saved_song_time:.1f}s for Live Stream")
                            elif self.active_layer == "AD":
                                print("   Stopped Ad for Live Stream")
                            
                            pygame.mixer.music.pause()
                        
                        # 2. Start Live Stream
                        self.start_live_stream()
                    
                    # While in LIVE mode, we just loop and continue
                    # (VLC handles the playing thread)
                    continue 

                # --- PRIORITY 2: NORMAL SCHEDULE ---
                # If NOT Live, we check if the standard schedule is active
                
                # First, cleanup Live Mode if we just exited it
                if self.active_layer == "LIVE":
                    print("🟢 LIVE MODE DISABLED (Time Window Ended)")
                    self.stop_live_stream()
                    self.active_layer = "IDLE" # Reset to IDLE/SONG so we can decide below

                # Check Standard Schedule Verification
                if self.is_schedule_active(current_dt):
                    
                    # Schedule IS Active. We should be playing Songs/Ads.

                    # Check for Queue Updates
                    if current_time - self.last_queue_check_time >= 5:
                        self._check_and_update_queues()
                        self.last_queue_check_time = current_time

                        # Periodic sync of unsent ad logs (every `sync_interval` seconds)
                        try:
                            if current_time - self.last_sync_time >= self.sync_interval:
                                self._sync_unsent_ad_logs()
                                self.last_sync_time = current_time
                        except Exception:
                            pass

                    # If we were IDLE (or just exited LIVE), kickstart playback
                    if self.active_layer == "IDLE" or self.active_layer == "LIVE":
                        self.active_layer = "SONG"
                        # If we have a queue, start/resume
                        if self.song_queue:
                            # If we have saved time (from Live interruption), resume
                            resume_needed = (self.saved_song_time > 0)
                            self.start_song(resume=resume_needed)
                        else:
                            # Queue empty?
                            # print("Schedule active but Song Queue empty.") 
                            pass
                    
                    # Check if music is playing
                    is_busy = pygame.mixer.music.get_busy()

                    # --- LAYER 2: ADS ---
                    if self.active_layer == "AD":
                        if not is_busy:
                            # print("✓ Ad completed")
                            # Remove .playing marker for the ad that just finished
                            try:
                                current_ad_data = self.ad_queue[self.current_ad_index - 1] if self.current_ad_index > 0 and self.current_ad_index-1 < len(self.ad_queue) else None
                                current_ad_path = current_ad_data['path'] if current_ad_data else None
                                if current_ad_path:
                                    self._remove_play_marker(current_ad_path)
                            except Exception:
                                pass

                            # Update ad log end time if we have a current ad log id
                            try:
                                if getattr(self, 'current_ad_log_id', None):
                                    try:
                                        self._update_ad_log_end(self.current_ad_log_id)
                                    except Exception:
                                        pass
                                    # Clear after updating
                                    try:
                                        self.current_ad_log_id = None
                                    except Exception:
                                        self.current_ad_log_id = None
                            except Exception:
                                pass

                            # If the thing that just finished was a scheduled announcement,
                            # handle it first (reschedule for next interval and resume song)
                            try:
                                if self.announcement_playing:
                                    self.announcement_playing = False
                                    # Remove .playing marker for the announcement file so it doesn't remain locked
                                    try:
                                        if self.announcement_pending:
                                            self._remove_play_marker(self.announcement_pending)
                                    except Exception:
                                        pass
                                    # Don't delete temp file - we'll reuse it for repeat announcements
                                    # Reschedule announcement for next interval
                                    if self.station_name_play_after_second:
                                        self.next_station_announce_time = time.time() + float(self.station_name_play_after_second)
                                    # Keep announcement_pending so it can be reused
                                    # Resume song
                                    self.last_ad_time = time.time()
                                    self.start_song(resume=True)
                                    continue
                            except Exception:
                                pass

                            # If these ads were tied to a song, continue playing the sequence
                            # (song-tied ads should play consecutively). For interval-based
                            # override mode, only one ad should interrupt the song — after
                            # the ad completes resume the song and let the timer schedule
                            # the next ad later.
                            if self._ads_playing_for_song:
                                # If more ads remain in this song-tied sequence, play next
                                if self.current_ad_index < len(self.ad_queue):
                                    self.trigger_ad()
                                else:
                                    # All ads in this sequence finished
                                    self.last_ad_time = time.time()
                                    # preserve mode so we can decide next action
                                    mode = self._ads_playing_for_song_mode
                                    # restore backed-up ad queue
                                    try:
                                        if self.ad_queue_backup is not None:
                                            self.ad_queue = self.ad_queue_backup
                                    except Exception:
                                        pass
                                    self.ad_queue_backup = None

                                    # Clear playing-for-song flags
                                    self._ads_playing_for_song = False
                                    self._ads_playing_for_song_mode = None

                                    # If a pending song was set, restore its index.
                                    # Prefer the stored index (safe across queue rebuilds),
                                    # otherwise fall back to finding by path.
                                    try:
                                        restored = False
                                        if self.pending_song_index is not None:
                                            if 0 <= self.pending_song_index < len(self.song_queue):
                                                self.current_song_index = self.pending_song_index
                                                restored = True
                                        if not restored and self.pending_song_to_start and self.pending_song_to_start in self.song_queue:
                                            self.current_song_index = self.song_queue.index(self.pending_song_to_start)
                                    except Exception as e:
                                        print(f"[DEBUG] restore exception: {e}")

                                    self.pending_song_to_start = None
                                    self.pending_song_index = None
                                    # Ads were scheduled before the song, start it in resume mode
                                    # so start_song doesn't re-trigger the same ads.
                                    # Before resuming the pending song, check if a station announcement
                                    # is scheduled and should be played. Ads have priority, so
                                    # we only play announcement now (after song-tied ads)
                                    try:
                                        if (self.announcement_pending or self.announcement_sound) and not self.announcement_playing:
                                            ann_source = self.announcement_sound if self.announcement_sound else self.announcement_pending
                                            if ann_source is not None and (not isinstance(ann_source, str) or os.path.exists(ann_source)):
                                                print(f"[ANN] Playing post-ad scheduled announcement. method={self._get_announcement_source_label(ann_source)}")
                                                self.announcement_playing = True
                                                if isinstance(ann_source, str):
                                                    self.active_layer = "AD"
                                                    pygame.mixer.music.stop()
                                                    self.play_audio_file(ann_source)
                                                else:
                                                    self.active_layer = "SONG"
                                                    self.play_announcement_duck(ann_source)
                                                # when this announcement finishes, AD completion logic will resume song
                                                continue
                                    except Exception:
                                        pass

                                    self.start_song(resume=True)
                            else:
                                # Interval-based override mode: resume song and set last_ad_time
                                self.last_ad_time = time.time()
                                try:
                                    if (self.announcement_pending or self.announcement_sound) and not self.announcement_playing:
                                        ann_source = self.announcement_sound if self.announcement_sound else self.announcement_pending
                                        if ann_source is not None and (not isinstance(ann_source, str) or os.path.exists(ann_source)):
                                            print(f"[ANN] Playing scheduled station announcement. method={self._get_announcement_source_label(ann_source)}")
                                            self.announcement_playing = True
                                            if isinstance(ann_source, str):
                                                self.active_layer = "AD"
                                                pygame.mixer.music.stop()
                                                self.play_audio_file(ann_source)
                                            else:
                                                self.active_layer = "SONG"
                                                self.play_announcement_duck(ann_source)
                                            continue
                                except Exception:
                                    pass

                                self.start_song(resume=True)
                            pass
                    
                    # --- CHECK AD INTERVAL (Only if playing song) ---
                    elif self.active_layer == "SONG":
                        if not self.song_queue:
                            continue

                        # If station announcement is currently playing (duck/jingle path),
                        # do not advance song/ad state until announcement completes.
                        if self.announcement_playing and not is_busy:
                            print("[ANN] Song ended during announcement; deferring next song/ad until announcement completes.")
                            continue

                        # If Pygame stopped (song finished), play next
                        if not is_busy:
                            # Check if song finished too quickly (likely corrupt)
                            elapsed = time.time() - self.current_start_time
                            if elapsed < 2.0:
                                print(f"Song finished too quickly ({elapsed:.1f}s), likely corrupt. Skipping.")
                                # Mark as incomplete and move on
                                if self.current_log_id:
                                    self._update_song_log(self.current_log_id, elapsed, is_complete=False)
                                    self.current_log_id = None
                                # Remove playing marker for this (corrupt) song
                                try:
                                    if self.current_song_path:
                                        self._remove_play_marker(self.current_song_path)
                                except Exception:
                                    pass

                                self.current_song_index += 1
                                self.saved_song_time = 0
                                if self.current_song_index < len(self.song_queue):
                                    self.start_song(resume=False)
                                else:
                                    self.current_song_index = 0
                                    self.start_song(resume=False)
                            else:
                                print("Song finished.")
                                # Remove playing marker for completed song
                                try:
                                    if self.current_song_path:
                                        self._remove_play_marker(self.current_song_path)
                                except Exception:
                                    pass

                                # Mark song log complete
                                try:
                                    if self.current_log_id:
                                        self._update_song_log(self.current_log_id, self.current_song_duration, is_complete=True)
                                        self.current_log_id = None
                                        self.current_song_duration = 0
                                except Exception:
                                    pass

                                # No song-tied ads logic here - ads only play BEFORE songs.
                                # Simply proceed to next song.
                                self.play_next_song()
                        
                        # Regenerate announcement if needed (for repeat announcements)
                        # Trigger regeneration if source is missing OR prefix/suffix changed in config.
                        ann_affix_changed = False
                        try:
                            cur_pre, cur_post = self._load_announcement_affixes()
                            if (getattr(self, 'announcement_prefix_used', None) != cur_pre
                                    or getattr(self, 'announcement_postfix_used', None) != cur_post):
                                ann_affix_changed = True
                        except Exception:
                            ann_affix_changed = False

                        if ann_affix_changed and (self.announcement_pending or self.announcement_sound):
                            try:
                                if self.announcement_is_temp and self.announcement_pending and os.path.exists(self.announcement_pending):
                                    os.remove(self.announcement_pending)
                            except Exception:
                                pass
                            self.announcement_pending = None
                            self.announcement_sound = None
                            self.announcement_source_type = 'none'
                            self.announcement_is_temp = False
                            print("[ANN] Announcement template changed in config. Regenerating cached announcement.")

                        # Check if announcement file/sound is missing or was reset due to config update.
                        if (self.announce_station_name
                                and self.next_station_announce_time is not None
                                and self.next_location
                                and self.announcement_scheduled_for_song == self.current_song_index
                                and self.announcement_sound is None
                                and (not self.announcement_pending or not os.path.exists(self.announcement_pending))):
                            # Regenerate the announcement file
                            print(f"[ANN] Regenerating announcement for '{self.next_location}'")
                            try:
                                live = self.generate_live_announcement_sound(self.next_location)
                                if live:
                                    self.announcement_sound = live
                                    self.announcement_pending = None
                                    self.announcement_source_type = 'live-tts'
                                    self.announcement_is_temp = False
                                    print("[ANN] Successfully generated live in-memory announcement")
                                else:
                                    temp = self.generate_temp_announcement(self.next_location)
                                    if temp:
                                        self.announcement_pending = temp
                                        self.announcement_sound = None
                                        self.announcement_source_type = 'temp-file'
                                        self.announcement_is_temp = True
                                        print(f"[ANN] Successfully generated temp announcement: {temp}")
                                    else:
                                        print("[ANN] Temp generation failed, trying persistent method")
                                        self.announcement_pending = self.create_station_announcement(self.next_location)
                                        self.announcement_sound = None
                                        self.announcement_source_type = 'persistent-file'
                                        self.announcement_is_temp = False
                                        if self.announcement_pending:
                                            print(f"[ANN] Successfully generated persistent announcement: {self.announcement_pending}")
                            except Exception as e:
                                print(f"[ANN] Error generating announcement: {e}")
                                pass
                        
                        # Check if it's time to play station announcement for this song
                        if (self.announce_station_name and (self.announcement_pending or self.announcement_sound) and not self.announcement_playing
                                and self.next_station_announce_time is not None
                                and current_time >= self.next_station_announce_time):
                            ann_source = self.announcement_sound if self.announcement_sound else self.announcement_pending
                            # Verify the announcement file exists before trying to play
                            if isinstance(ann_source, str) and not os.path.exists(ann_source):
                                print(f"[ANN] Announcement file not found: {self.announcement_pending}, skipping")
                                # Reset for next interval
                                if self.station_name_play_after_second:
                                    self.next_station_announce_time = time.time() + float(self.station_name_play_after_second)
                                self.announcement_pending = None
                                self.announcement_source_type = 'none'
                            elif self.active_layer == 'SONG':
                                # If an ad is currently playing, let ad finish (ads have priority).
                                print(f"Scheduled station announcement time reached — playing announcement now (duck). method={self._get_announcement_source_label(ann_source)}")
                                # Try non-interrupting duck: fade song down and play announcement on separate Channel
                                try:
                                    jingle_path = os.path.join(os.path.dirname(__file__), 'static', 'station_name_helper', 'ting_tong.mpeg')
                                    if os.path.exists(jingle_path):
                                        scheduled = self.play_announcement_with_jingles(ann_source, jingle_path)
                                    else:
                                        scheduled = self.play_announcement_duck(ann_source)
                                    if scheduled:
                                        # We started background announcement; do not stop song
                                        # mark announcement as playing so scheduler won't re-trigger
                                        self.announcement_playing = True
                                        # leave active_layer as SONG so playback continues
                                        continue
                                except Exception as e:
                                    print(f"[ANN] Duck failed: {e}")
                                    pass
                                # Fallback to interrupting behavior if ducking couldn't be used
                                try:
                                    if self.current_song_path:
                                        self._remove_play_marker(self.current_song_path)
                                except Exception:
                                    pass
                                if isinstance(ann_source, str):
                                    pygame.mixer.music.stop()
                                    self.announcement_playing = True
                                    self.active_layer = 'AD'
                                    self.play_audio_file(ann_source)
                                else:
                                    # Keep song playing mode for in-memory source if interrupt fallback is reached.
                                    self.active_layer = 'SONG'
                                    self.announcement_playing = False
                                    if self.station_name_play_after_second:
                                        self.next_station_announce_time = time.time() + float(self.station_name_play_after_second)
                                # announcement will be marked played in AD completion logic
                                # and song will resume afterwards

                        # Check Ad Timer
                        elif self.ad_interval > 0 or self.current_dynamic_interval is not None:
                            target_interval = self.current_dynamic_interval if self.current_dynamic_interval is not None else self.ad_interval
                            if (not self.announcement_playing) and target_interval > 0 and (current_time - self.last_ad_time > target_interval):
                                self.trigger_ad()
                        
                        # Update Song Log every minute for long songs
                        # if self.current_log_id and self.current_song_duration > 60:
                        if current_time - self.last_log_update_time >= 10:
                            elapsed = time.time() - self.current_start_time
                            self._update_song_log(self.current_log_id, elapsed, is_complete=False)
                            self.last_log_update_time = current_time

                else:
                    # --- PRIORITY 3: IDLE ---
                    # Schedule is NOT active, and we are NOT in Live mode.
                    # Stop everything.
                    
                    if self.active_layer != "IDLE":
                        print("⛔ Schedule not active (Date/Time/Exception). Stopping playback.")
                        
                        if pygame.mixer.music.get_busy():
                            pygame.mixer.music.stop()
                            try:
                                if self.current_song_path:
                                    self._remove_play_marker(self.current_song_path)
                            except Exception:
                                pass
                        
                            # Ensure Live is stopped (defensive)
                            if self.vlc_player and hasattr(self.vlc_player, 'is_playing') and self.vlc_player.is_playing():
                                self.stop_live_stream()
                        
                        self.active_layer = "IDLE"
                    
                    # Sleep longer when idle to save CPU
                    time.sleep(1)

        except KeyboardInterrupt:
            print("Stopping Player (KeyboardInterrupt)...")
            self.stop()

        # Ensure resources cleaned up on normal exit as well
        finally:
            try:
                self.stop()
            except Exception:
                pass

    def stop(self):
        """Stop playback loop and cleanup resources gracefully."""
        # Prevent multiple stop attempts
        if not getattr(self, '_running', True):
            return
        self._running = False
        # On shutdown, persist current song progress so restart can resume
        try:
            if self.current_log_id and self.current_start_time:
                try:
                    elapsed = time.time() - self.current_start_time
                    if elapsed < 0:
                        elapsed = 0
                    # Save elapsed play time to DB (mark as not complete)
                    try:
                        self._update_song_log(self.current_log_id, elapsed, is_complete=False)
                    except Exception:
                        pass
                except Exception:
                    pass
        except Exception:
            pass
        try:
            if self.vlc_player:
                try:
                    self.vlc_player.stop()
                except Exception:
                    pass
        except Exception:
            pass

        try:
            pygame.mixer.music.stop()
        except Exception:
            pass

        try:
            if self.current_song_path:
                self._remove_play_marker(self.current_song_path)
        except Exception:
            pass

        try:
            pygame.quit()
        except Exception:
            pass

if __name__ == "__main__":
    manager = PlaybackManager()
    manager.run()
