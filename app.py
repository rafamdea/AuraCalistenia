from __future__ import annotations

import base64
import csv
import copy
import hashlib
import gzip
import html
import json
import os
import re
import secrets
import shutil
import smtplib
import threading
import time
import unicodedata
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import default
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

try:
    from pypdf import PdfReader
except Exception:  # pragma: no cover - optional dependency until PDF import is used
    PdfReader = None

try:
    from openpyxl import load_workbook
except Exception:  # pragma: no cover - optional dependency until Excel import is used
    load_workbook = None

try:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
except Exception:  # pragma: no cover - optional dependency until PDF export is used
    colors = None
    A4 = None
    getSampleStyleSheet = None
    ParagraphStyle = None
    mm = None
    HRFlowable = None
    Paragraph = None
    SimpleDocTemplate = None
    Spacer = None
    Table = None
    TableStyle = None

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover - Python fallback
    ZoneInfo = None

try:
    import psycopg
except Exception:  # pragma: no cover - optional dependency until DATABASE_URL is used
    psycopg = None

try:
    import psycopg2
except Exception:  # pragma: no cover - compatibility fallback
    psycopg2 = None

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("AURA_DATA_DIR", str(BASE_DIR / "data")))
UPLOAD_DIR = Path(os.environ.get("AURA_UPLOAD_DIR", str(BASE_DIR / "uploads")))
INDEX_TEMPLATE = BASE_DIR / "index.html"
ADMIN_TEMPLATE = BASE_DIR / "admin.html"
PORTAL_TEMPLATE = BASE_DIR / "portal.html"

EVENTS_PATH = DATA_DIR / "events.json"
VIDEOS_PATH = DATA_DIR / "videos.json"
APPLICATIONS_PATH = DATA_DIR / "applications.json"
SUBMISSIONS_PATH = DATA_DIR / "submissions.json"
CHATS_PATH = DATA_DIR / "chats.json"
SESSIONS_PATH = DATA_DIR / "sessions.json"
SETTINGS_PATH = DATA_DIR / "settings.json"
CONTENT_PATH = DATA_DIR / "content.json"
PASSWORD_RESETS_PATH = DATA_DIR / "password_resets.json"
APPLICATION_REVIEW_TOKENS_PATH = DATA_DIR / "application_review_tokens.json"
VISITS_PATH = DATA_DIR / "visits.json"

DATA_LOCK = threading.Lock()
VISIT_STATS_LOCK = threading.Lock()
ADMIN_SESSION_COOKIE = "aura_admin_session"
USER_SESSION_COOKIE = "aura_user_session"
VISIT_COOKIE = "aura_visit_id"
SESSION_TTL = 12 * 60 * 60
USER_HOME_GRACE_TTL = 5 * 60
RESET_TOKEN_TTL = 60 * 60
APPLICATION_REVIEW_TOKEN_TTL = 7 * 24 * 60 * 60
VISIT_COOKIE_TTL = 365 * 24 * 60 * 60
VISIT_HISTORY_DAYS = 180
MAX_UPLOAD_BYTES = 50 * 1024 * 1024

ALLOWED_VIDEO_EXT = {".mp4", ".webm", ".ogg", ".mov"}
ALLOWED_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}


def normalize_database_url(raw_value: str) -> str:
    value = str(raw_value or "").strip()
    if not value:
        return ""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1].strip()
    lowered = value.lower()
    if lowered.startswith("psql "):
        match = re.search(r"(postgres(?:ql)?://[^\s'\"]+)", value)
        if match:
            value = match.group(1).strip()
    return value


def resolve_database_url() -> tuple[str, str]:
    candidates = [
        "DATABASE_URL",
        "AURA_DATABASE_URL",
        "NEON_DATABASE_URL",
        "POSTGRES_URL",
        "POSTGRESQL_URL",
    ]
    for key in candidates:
        cleaned = normalize_database_url(os.environ.get(key, ""))
        if cleaned:
            return cleaned, key
    return "", ""


def normalize_env_literal(raw_value: str | None) -> str:
    value = str(raw_value or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1].strip()
    return value


DATABASE_URL, DATABASE_URL_SOURCE = resolve_database_url()
MEDIA_BASE_URL = normalize_env_literal(os.environ.get("AURA_MEDIA_BASE_URL", "")).rstrip("/")
DB_TABLE = os.environ.get("AURA_DB_TABLE", "aura_state").strip() or "aura_state"
if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", DB_TABLE):
    DB_TABLE = "aura_state"
DEFAULT_ADMIN_USERNAME = "rmonale"
DEFAULT_ADMIN_PASSWORD = "Adminaura123!"
SITE_TIMEZONE_NAME = normalize_env_literal(os.environ.get("AURA_SITE_TIMEZONE", "Europe/Madrid")) or "Europe/Madrid"
if ZoneInfo is not None:
    try:
        SITE_TIMEZONE = ZoneInfo(SITE_TIMEZONE_NAME)
    except Exception:
        SITE_TIMEZONE = ZoneInfo("Europe/Madrid")
else:
    SITE_TIMEZONE = None
DAY_LABELS = ["Lunes", "Martes", "Miercoles", "Jueves", "Viernes", "Sabado", "Domingo"]
DB_LAST_ERROR = ""
SMTP_LAST_ERROR = ""
JSON_CACHE_LOCK = threading.Lock()
JSON_CACHE: dict[str, tuple[float, object]] = {}
TEMPLATE_CACHE_LOCK = threading.Lock()
TEMPLATE_CACHE: dict[str, tuple[float, str]] = {}
STORAGE_STATUS_CACHE_LOCK = threading.Lock()
STORAGE_STATUS_CACHE: tuple[float, dict] | None = None
BACKGROUND_TASKS_LOCK = threading.Lock()
BACKGROUND_TASKS: set[threading.Thread] = set()
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
PLAN_BLOCK_TYPES = {"superset", "emom", "unbroken"}
try:
    JSON_CACHE_TTL_SECONDS = max(float(os.environ.get("AURA_CACHE_TTL_SECONDS", "60")), 0.0)
except ValueError:
    JSON_CACHE_TTL_SECONDS = 60.0
try:
    STORAGE_STATUS_CACHE_TTL_SECONDS = max(
        float(os.environ.get("AURA_STORAGE_STATUS_TTL_SECONDS", "30")),
        0.0,
    )
except ValueError:
    STORAGE_STATUS_CACHE_TTL_SECONDS = 30.0


def current_site_datetime() -> datetime:
    if SITE_TIMEZONE is None:
        return datetime.now()
    return datetime.now(SITE_TIMEZONE)


def site_datetime_from_timestamp(timestamp: int | float) -> datetime:
    if SITE_TIMEZONE is None:
        return datetime.fromtimestamp(timestamp)
    return datetime.fromtimestamp(timestamp, tz=SITE_TIMEZONE)


@dataclass
class UploadedFile:
    filename: str
    file: BytesIO


class StoragePersistenceError(RuntimeError):
    """Raised when strict persistence mode blocks local JSON fallback."""

PLACEHOLDER_SVG = """
<svg viewBox=\"0 0 320 220\" role=\"img\" aria-label=\"Video placeholder\">
  <rect width=\"320\" height=\"220\" fill=\"#0b1f17\" rx=\"20\"/>
  <polygon points=\"130,80 230,110 130,140\" fill=\"#48eaa9\"/>
  <rect x=\"20\" y=\"20\" width=\"280\" height=\"180\" fill=\"none\" stroke=\"#48eaa9\" stroke-width=\"2\" opacity=\"0.6\"/>
</svg>
""".strip()

DEFAULT_EVENTS = [
    {
        "id": "evt_1",
        "date": "16-19 ABR 2026",
        "location": "Colonia, Alemania",
        "title": "Calisthenics Cup 2026",
        "description": "FIBO Fitness Convention.",
        "tag": "Europa",
    },
    {
        "id": "evt_2",
        "date": "MAR/ABR 2026",
        "location": "Malaga, Espana",
        "title": "Copa Malaga",
        "description": "Fecha prevista entre marzo y abril.",
        "tag": "Nacional",
    },
    {
        "id": "evt_3",
        "date": "14-15 MAR 2026",
        "location": "O Porto, Portugal",
        "title": "Endurance Battles",
        "description": "Eagle Calisthenics.",
        "tag": "Europa",
    },
]

DEFAULT_VIDEOS = [
    {
        "id": "vid_1",
        "tag": "Dominadas",
        "title": "Disciplina en la barra",
        "description": "Serie limpia con foco militar.",
        "layout": "tall",
        "video_url": "FOTOS/dominadas.mp4",
        "file": "",
    },
    {
        "id": "vid_2",
        "tag": "Muscle up",
        "title": "Transición precisa",
        "description": "Explosivo y controlado.",
        "layout": "wide",
        "video_url": "FOTOS/muscle-up.mp4",
        "file": "",
    },
    {
        "id": "vid_3",
        "tag": "Pino",
        "title": "Línea en silencio",
        "description": "Balance y respiración.",
        "layout": "",
        "video_url": "FOTOS/pino-video.mp4",
        "file": "",
    },
    {
        "id": "vid_4",
        "tag": "Front lever",
        "title": "Horizonte quieto",
        "description": "Control total en estáticos.",
        "layout": "tall",
        "video_url": "FOTOS/front-lever.mp4",
        "file": "",
    },
    {
        "id": "vid_5",
        "tag": "Fondos",
        "title": "Fondo profundo",
        "description": "Ritmo de resistencia brutal.",
        "layout": "wide",
        "video_url": "FOTOS/fondos.mp4",
        "file": "",
    },
    {
        "id": "vid_6",
        "tag": "Back lever",
        "title": "Reversa total",
        "description": "Control posterior con aura.",
        "layout": "",
        "video_url": "FOTOS/back-lever.mp4",
        "file": "",
    },
]

DEFAULT_TRAINING_PLAN = {
    "title": "",
    "weeks": [
        {
            "title": "",
            "summary": "",
            "days": [{"title": "", "rest": False, "items": []} for _ in range(7)],
        }
        for _ in range(4)
    ],
}

LEGACY_DEFAULT_PLAN_TITLE = "Plan 4 semanas - primera dominada"
LEGACY_DEFAULT_WEEK_TITLES = {
    "Semana 01 - Base y técnica",
    "Semana 02 - Fuerza inicial",
    "Semana 03 - Control y potencia",
    "Semana 04 - Primer intento",
}

SPONSOR_PULLUP_URL = "https://pullup-dip.com/?ref=pullup-dip.com%3Fref%3Drafamdea&utm_source=influenzer"
SPONSOR_ZUMUB_URL = "https://www.zumub.com/ES/"

LEGACY_PUBLIC_CONTENT = {'hero': {'eyebrow': 'Entrenamiento gratuito · 4 semanas',
          'title': 'AURA CALISTENIA',
          'subtitle': 'Plan gratuito de 4 semanas para dominar dominadas, muscle up y pino con '
                      'disciplina real.'},
 'stats': [{'value': '4', 'label': 'Semanas intensas'},
           {'value': '7', 'label': 'Habilidades clave'},
           {'value': 'GRATIS!', 'label': '0€ costo de entrada'}],
 'program': {'title': 'Evolución del pino libre',
             'lead': 'En este programa trabajamos los puntos débiles que desbloquean cada skill. Aquí '
                     'tienes la evolución del pino libre con las 4 progresiones clave.',
             'highlight_title': 'Progresiones que desbloquean el equilibrio',
             'highlight_text': 'Cada fase ataca un punto crítico: fuerza de empuje, entrada al pino, '
                               'potencia en flexión asistida y control total de la línea corporal.',
             'bullets': ['Empuje vertical y fuerza de hombro.',
                         'Entrada al pino con asistencia y control.',
                         'Flexiones de pino asistidas para potencia.',
                         'Tensión corporal y equilibrio estable con las manos.'],
             'image': 'FOTOS/pino.jpg',
             'image_caption': 'Pino libre en acción'},
 'bio': {'eyebrow': 'Biografía',
         'name': 'Rafa Montero de Espinosa',
         'paragraphs': ['Teniente de Navío, 27 años. En marzo de 2024 cambié el running por la '
                        'calistenia desde cero: no podía hacer ni una dominada ni un fondo. En abril '
                        'empecé con entrenador personal y un plan de fuerza base, templando disciplina '
                        'militar y obsesión por la técnica.',
                        'En octubre de 2025 volví a parques, barras y suelo. En pocos meses desbloqueé '
                        'pino, front lever y back lever, y elevé la resistencia. Debuté en Málaga el 19 '
                        'de diciembre y hoy me preparo para competir en resistencia con la meta de '
                        'estar entre los mejores. Mi sello es la disciplina: cero alcohol, cero tabaco '
                        'y una vida dedicada a progresar cada día.'],
         'signature': 'Teniente de Navío · Entrenador',
         'image': 'FOTOS/bio-creador.jpg',
         'image_caption': ''}}

DEFAULT_CONTENT = {'hero': {'eyebrow': 'Entrenamiento personalizado · Con Rafa',
          'title': 'Tu fuerza. Tu camino. Tu Aura.',
          'subtitle': 'Entrena calistenia con un plan hecho para ti. Construye fuerza, mejora tu '
                      'técnica y avanza hacia tus objetivos con seguimiento personal.'},
 'stats': [{'value': 'A tu medida', 'label': 'Tu nivel y tus objetivos'},
           {'value': 'Contigo', 'label': 'Seguimiento personal'},
           {'value': 'Tu espacio', 'label': 'Portal de entrenamiento'}],
 'bio': {'eyebrow': 'Biografía',
         'name': 'Rafa Montero de Espinosa',
         'paragraphs': ['En marzo de 2024 empecé en la calistenia desde cero: no podía hacer ni una '
                        'dominada ni un fondo. Entrenar con una planificación y trabajar la técnica '
                        'cambió mi forma de progresar.',
                        'Soy Rafa Montero de Espinosa, Teniente de Navío y entrenador. La disciplina '
                        'forma parte de mi día a día, pero sé que cada persona tiene su propio ritmo. '
                        'En Aura quiero ayudarte a encontrar el tuyo y avanzar con un objetivo claro.'],
         'signature': 'Teniente de Navío · Entrenador',
         'image': 'assets/rafa.webp',
         'image_caption': ''},
 'program': {'title': 'Tu objetivo merece un plan propio.',
             'lead': 'Desde tu primera dominada hasta esa skill que se resiste. Trabajamos con una '
                     'planificación adaptada a tu punto de partida.',
             'highlight_title': 'Un plan que evoluciona contigo.',
             'highlight_text': 'Sesiones organizadas con ejercicios, series y progresiones para saber '
                               'qué trabajar en cada entrenamiento.',
             'bullets': ['Plan adaptado a tu nivel y objetivo.',
                         'Registro de sesiones y progreso.',
                         'Chat directo con tu entrenador.',
                         'Revisión de dificultades y ajustes.'],
             'image': 'assets/rafa-portada.webp',
             'image_caption': 'Pino libre en acción'},
 'contact': {'email': 'rafamdeeales@gmail.com',
             'phone': '+34 644 660 583',
             'city': 'Sevilla, España',
             'instagram': '@rafamdea'},
 'sponsors': [{'name': 'PULLUP&DIP',
               'logo': 'LOGOS/pullupanddip.png',
               'url': 'https://pullup-dip.com/?ref=pullup-dip.com%3Fref%3Drafamdea&utm_source=influenzer'},
              {'name': 'ZUMUB', 'logo': 'LOGOS/zumub.png', 'url': 'https://www.zumub.com/ES/'}]}


DEFAULT_VISIT_STATS = {
    "total_views": 0,
    "unique_visitors": 0,
    "last_visit_at": 0,
    "daily_views": {},
}


def hash_password(password: str, salt: bytes | None = None) -> tuple[str, str]:
    if salt is None:
        salt = secrets.token_bytes(16)
    hashed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
    return base64.b64encode(salt).decode("ascii"), base64.b64encode(hashed).decode("ascii")


def verify_password(password: str, salt_b64: str, hash_b64: str) -> bool:
    try:
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
    except (ValueError, TypeError):
        return False
    hashed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
    return secrets.compare_digest(hashed, expected)


def db_enabled() -> bool:
    return bool(DATABASE_URL)


def remember_db_error(exc: Exception) -> None:
    global DB_LAST_ERROR
    DB_LAST_ERROR = f"{type(exc).__name__}: {exc}"


def remember_smtp_error(exc: Exception) -> None:
    global SMTP_LAST_ERROR
    SMTP_LAST_ERROR = f"{type(exc).__name__}: {exc}"


def clear_smtp_error() -> None:
    global SMTP_LAST_ERROR
    SMTP_LAST_ERROR = ""


def run_background_task(func, *args, **kwargs) -> None:
    thread_ref: dict[str, threading.Thread] = {}

    def worker() -> None:
        try:
            func(*args, **kwargs)
        except Exception as exc:
            remember_smtp_error(exc)
        finally:
            with BACKGROUND_TASKS_LOCK:
                thread = thread_ref.get("thread")
                if thread is not None:
                    BACKGROUND_TASKS.discard(thread)

    thread = threading.Thread(target=worker, daemon=True)
    thread_ref["thread"] = thread
    with BACKGROUND_TASKS_LOCK:
        BACKGROUND_TASKS.add(thread)
    thread.start()


def run_background_job(func, *args, **kwargs) -> None:
    thread_ref: dict[str, threading.Thread] = {}

    def worker() -> None:
        try:
            func(*args, **kwargs)
        except Exception as exc:
            print(f"Error en tarea de fondo: {exc}")
        finally:
            with BACKGROUND_TASKS_LOCK:
                thread = thread_ref.get("thread")
                if thread is not None:
                    BACKGROUND_TASKS.discard(thread)

    thread = threading.Thread(target=worker, daemon=True)
    thread_ref["thread"] = thread
    with BACKGROUND_TASKS_LOCK:
        BACKGROUND_TASKS.add(thread)
    thread.start()


def clone_json_data(data):
    return copy.deepcopy(data)


def cache_key_for_path(path: Path) -> str:
    return str(path.resolve())


def cache_get_json(path: Path):
    if JSON_CACHE_TTL_SECONDS <= 0:
        return None
    key = cache_key_for_path(path)
    now = time.monotonic()
    with JSON_CACHE_LOCK:
        cached = JSON_CACHE.get(key)
        if not cached:
            return None
        stored_at, stored_value = cached
        if now - stored_at > JSON_CACHE_TTL_SECONDS:
            JSON_CACHE.pop(key, None)
            return None
    return clone_json_data(stored_value)


def cache_set_json(path: Path, data) -> None:
    if JSON_CACHE_TTL_SECONDS <= 0:
        return
    key = cache_key_for_path(path)
    with JSON_CACHE_LOCK:
        JSON_CACHE[key] = (time.monotonic(), clone_json_data(data))


def is_valid_email(value: str) -> bool:
    return bool(EMAIL_RE.fullmatch(str(value or "").strip()))


def open_db_connection():
    if not db_enabled():
        return None
    if psycopg is not None:
        return psycopg.connect(DATABASE_URL, autocommit=True, connect_timeout=5)
    if psycopg2 is not None:
        conn = psycopg2.connect(DATABASE_URL, connect_timeout=5)
        conn.autocommit = True
        return conn
    raise RuntimeError("DATABASE_URL está definido pero no hay driver PostgreSQL instalado (psycopg/psycopg2).")


DB_REQUEST = threading.local()


@contextmanager
def db_connect():
    request_scoped = getattr(DB_REQUEST, "active", False)
    conn = getattr(DB_REQUEST, "connection", None) if request_scoped else None
    if conn is None or conn.closed:
        conn = open_db_connection()
        if request_scoped:
            DB_REQUEST.connection = conn
    try:
        yield conn
    except Exception:
        if conn is not None:
            conn.close()
        if request_scoped:
            DB_REQUEST.connection = None
        raise
    finally:
        if not request_scoped and conn is not None:
            conn.close()


def db_key_for_path(path: Path) -> str:
    return path.name


def get_storage_status() -> dict:
    global STORAGE_STATUS_CACHE
    strict_mode = REQUIRE_DB_STORAGE
    source_label = DATABASE_URL_SOURCE or "DATABASE_URL"
    if strict_mode and not db_enabled():
        return {
            "mode": "db_required_missing",
            "title": "NEON obligatorio sin configurar",
            "detail": f"Activa {source_label} en Render. El modo estricto bloquea guardado local JSON.",
            "strict": True,
        }
    if not db_enabled():
        return {
            "mode": "local",
            "title": "Modo temporal (JSON local)",
            "detail": "Este modo se borra al redeploy. Configura DATABASE_URL (o NEON_DATABASE_URL) en Render para guardar de forma persistente.",
            "strict": False,
        }

    if STORAGE_STATUS_CACHE_TTL_SECONDS > 0:
        now = time.monotonic()
        with STORAGE_STATUS_CACHE_LOCK:
            cached = STORAGE_STATUS_CACHE
        if cached and now - cached[0] <= STORAGE_STATUS_CACHE_TTL_SECONDS:
            return clone_json_data(cached[1])

    try:
        with db_connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        global DB_LAST_ERROR
        DB_LAST_ERROR = ""
        status = {
            "mode": "db_ok",
            "title": "Neon conectado",
            "detail": f"Guardado persistente activo ({DATABASE_URL_SOURCE or 'DATABASE_URL'}).",
            "strict": strict_mode,
        }
    except Exception as exc:
        remember_db_error(exc)
        if strict_mode:
            detail = (
                f"No se puede usar {DATABASE_URL_SOURCE or 'DATABASE_URL'} ahora mismo. "
                "Modo estricto activo: sin fallback a JSON local."
            )
        else:
            detail = (
                f"No se puede usar {DATABASE_URL_SOURCE or 'DATABASE_URL'} ahora mismo. "
                "Se usa JSON local temporal."
            )
        status = {
            "mode": "db_error",
            "title": "Error conectando con Neon",
            "detail": detail,
            "debug": f"{type(exc).__name__}: {exc}",
            "strict": strict_mode,
        }

    if STORAGE_STATUS_CACHE_TTL_SECONDS > 0:
        with STORAGE_STATUS_CACHE_LOCK:
            STORAGE_STATUS_CACHE = (time.monotonic(), clone_json_data(status))
    return status


def db_bootstrap() -> None:
    if not db_enabled():
        return
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {DB_TABLE} (
                  key TEXT PRIMARY KEY,
                  value JSONB NOT NULL,
                  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )


def db_has_key(path: Path) -> bool:
    key = db_key_for_path(path)
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT 1 FROM {DB_TABLE} WHERE key = %s LIMIT 1", (key,))
            row = cur.fetchone()
    return bool(row)


def db_load_json(path: Path, default):
    key = db_key_for_path(path)
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT value FROM {DB_TABLE} WHERE key = %s LIMIT 1", (key,))
            row = cur.fetchone()
    if not row:
        return default
    value = row[0]
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return value


def db_save_json(path: Path, data) -> None:
    key = db_key_for_path(path)
    payload = json.dumps(data, ensure_ascii=True)
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO {DB_TABLE} (key, value, updated_at)
                VALUES (%s, %s::jsonb, NOW())
                ON CONFLICT (key)
                DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
                """,
                (key, payload),
            )


def db_seed_json(path: Path, data) -> None:
    key = db_key_for_path(path)
    payload = json.dumps(data, ensure_ascii=True)
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO {DB_TABLE} (key, value, updated_at)
                VALUES (%s, %s::jsonb, NOW())
                ON CONFLICT (key)
                DO NOTHING
                """,
                (key, payload),
            )


def save_json_local(path: Path, data) -> None:
    with DATA_LOCK:
        with path.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=True)


def seed_json_key(path: Path, default) -> None:
    strict_mode = REQUIRE_DB_STORAGE
    if db_enabled():
        payload = default
        try:
            if path.exists():
                with path.open("r", encoding="utf-8") as handle:
                    payload = json.load(handle)
        except Exception:
            payload = default
        try:
            db_seed_json(path, payload)
            stored_payload = db_load_json(path, payload)
            cache_set_json(path, stored_payload)
            return
        except Exception as exc:
            remember_db_error(exc)
            if strict_mode:
                raise StoragePersistenceError(
                    f"No se pudo inicializar {path.name} en NEON ({DATABASE_URL_SOURCE or 'DATABASE_URL'})."
                ) from exc
    elif strict_mode:
        raise StoragePersistenceError(
            "AURA_REQUIRE_DB está activo, pero no hay DATABASE_URL/NEON_DATABASE_URL configurada."
        )
    if path.exists():
        return
    save_json_local(path, default)
    cache_set_json(path, default)


def load_json(path: Path, default):
    cached = cache_get_json(path)
    if cached is not None:
        return cached
    if db_enabled():
        try:
            loaded = db_load_json(path, default)
            cache_set_json(path, loaded)
            return clone_json_data(loaded)
        except Exception as exc:
            remember_db_error(exc)
    if not path.exists():
        cache_set_json(path, default)
        return clone_json_data(default)
    with DATA_LOCK:
        try:
            with path.open("r", encoding="utf-8") as handle:
                loaded = json.load(handle)
                cache_set_json(path, loaded)
                return clone_json_data(loaded)
        except json.JSONDecodeError:
            cache_set_json(path, default)
            return clone_json_data(default)


def save_json(path: Path, data) -> None:
    strict_mode = REQUIRE_DB_STORAGE
    if db_enabled():
        try:
            db_save_json(path, data)
            cache_set_json(path, data)
            return
        except Exception as exc:
            remember_db_error(exc)
            if strict_mode:
                raise StoragePersistenceError(
                    f"No se pudo guardar {path.name} en NEON ({DATABASE_URL_SOURCE or 'DATABASE_URL'})."
                ) from exc
    elif strict_mode:
        raise StoragePersistenceError(
            "AURA_REQUIRE_DB está activo, pero no hay DATABASE_URL/NEON_DATABASE_URL configurada."
        )
    save_json_local(path, data)
    cache_set_json(path, data)


def parse_bool_env(value: str | None, default_value: bool) -> bool:
    if value is None:
        return default_value
    cleaned = clean_env_value(value)
    return cleaned.lower() in {"1", "true", "yes", "on"}


def clean_env_value(value: str | None) -> str:
    raw = str(value or "").strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {"'", '"'}:
        return raw[1:-1].strip()
    return raw


def env_lookup_raw(key: str) -> tuple[str | None, str]:
    direct_variants = (key, key.upper(), key.lower())
    for candidate in direct_variants:
        if candidate in os.environ:
            return os.environ.get(candidate), candidate
    key_lower = key.lower()
    for candidate, raw in os.environ.items():
        if candidate.lower() == key_lower:
            return raw, candidate
    return None, ""


def env_first_with_source(*keys: str, default: str = "") -> tuple[str, str]:
    for key in keys:
        raw, source = env_lookup_raw(key)
        if raw is None:
            continue
        value = clean_env_value(raw)
        if value:
            return value, source or key
    return default, ""


def env_first(*keys: str, default: str = "") -> str:
    value, _ = env_first_with_source(*keys, default=default)
    return value


def parse_bool_env_keys_with_source(keys: list[str], default_value: bool) -> tuple[bool, str]:
    for key in keys:
        raw, source = env_lookup_raw(key)
        if raw is None or not clean_env_value(raw):
            continue
        return parse_bool_env(str(raw), default_value), source or key
    return default_value, ""


def parse_bool_env_keys(keys: list[str], default_value: bool) -> bool:
    value, _ = parse_bool_env_keys_with_source(keys, default_value)
    return value


REQUIRE_DB_STORAGE = parse_bool_env_keys(
    [
        "AURA_REQUIRE_DB",
        "AURA_REQUIRE_NEON",
        "AURA_REQUIRE_PERSISTENT_STORAGE",
    ],
    False,
)


def smtp_defaults_from_env() -> dict:
    host, host_source = env_first_with_source(
        "AURA_SMTP_HOST",
        "AURA_MAIL_HOST",
        "SMTP_HOST",
        "MAIL_HOST",
        "EMAIL_HOST",
        "GMAIL_SMTP_HOST",
    )
    username, username_source = env_first_with_source(
        "AURA_SMTP_USER",
        "AURA_SMTP_USERNAME",
        "AURA_MAIL_USER",
        "AURA_MAIL_USERNAME",
        "SMTP_USER",
        "SMTP_USERNAME",
        "MAIL_USER",
        "MAIL_USERNAME",
        "EMAIL_USER",
        "EMAIL_USERNAME",
        "GMAIL_USER",
        "GMAIL_EMAIL",
        "SMTP_LOGIN",
    )
    password, password_source = env_first_with_source(
        "AURA_SMTP_PASS",
        "AURA_SMTP_PASSWORD",
        "AURA_MAIL_PASS",
        "AURA_MAIL_PASSWORD",
        "SMTP_PASS",
        "SMTP_PASSWORD",
        "MAIL_PASS",
        "MAIL_PASSWORD",
        "EMAIL_PASS",
        "EMAIL_PASSWORD",
        "GMAIL_APP_PASSWORD",
        "GMAIL_PASS",
        "SMTP_APP_PASSWORD",
        "APP_PASSWORD",
    )
    from_name, from_source = env_first_with_source(
        "AURA_SMTP_FROM",
        "AURA_MAIL_FROM",
        "SMTP_FROM",
        "MAIL_FROM",
        "MAIL_FROM_NAME",
        "EMAIL_FROM",
        "FROM_NAME",
        default="AuraCalistenia",
    )
    admin_email, admin_source = env_first_with_source(
        "AURA_SMTP_ADMIN",
        "AURA_SMTP_ADMIN_EMAIL",
        "AURA_MAIL_ADMIN",
        "SMTP_ADMIN",
        "MAIL_ADMIN",
        "ADMIN_EMAIL",
        "SMTP_TO",
    )

    tls_keys = ["AURA_SMTP_TLS", "AURA_MAIL_TLS", "SMTP_TLS", "MAIL_TLS", "EMAIL_TLS"]
    ssl_keys = ["AURA_SMTP_SSL", "AURA_MAIL_SSL", "SMTP_SSL", "MAIL_SSL", "EMAIL_SSL"]
    enabled_keys = ["AURA_SMTP_ENABLED", "AURA_MAIL_ENABLED", "SMTP_ENABLED", "MAIL_ENABLED", "EMAIL_ENABLED"]

    use_ssl, ssl_source = parse_bool_env_keys_with_source(ssl_keys, False)
    use_tls, tls_source = parse_bool_env_keys_with_source(tls_keys, not use_ssl)

    port_raw, port_source = env_first_with_source(
        "AURA_SMTP_PORT",
        "AURA_MAIL_PORT",
        "SMTP_PORT",
        "MAIL_PORT",
        "EMAIL_PORT",
        "GMAIL_SMTP_PORT",
    )
    try:
        port = int(port_raw) if port_raw else (465 if use_ssl else 587)
    except ValueError:
        port = 465 if use_ssl else 587

    if host and ":" in host and not host.startswith(("http://", "https://")):
        host_part, port_part = host.rsplit(":", 1)
        if host_part and port_part.isdigit():
            host = host_part.strip()
            port = int(port_part)

    if not host and username.lower().endswith("@gmail.com"):
        host = "smtp.gmail.com"
    if username.lower().endswith("@gmail.com") and " " in password:
        password = password.replace(" ", "")
    if port == 465 and not use_ssl:
        use_ssl = True
        use_tls = False
    elif port == 587 and use_ssl:
        use_ssl = False
        use_tls = True
    if use_ssl and use_tls:
        use_tls = False
    if not use_ssl and not use_tls:
        host_lower = host.lower()
        if host_lower == "smtp.gmail.com" or username.lower().endswith("@gmail.com"):
            use_tls = True

    explicit_enabled, enabled_source = parse_bool_env_keys_with_source(enabled_keys, False)
    has_credentials = bool(host and username and password)
    enabled = explicit_enabled or has_credentials

    return {
        "enabled": enabled,
        "host": host,
        "port": port,
        "username": username,
        "password": password,
        "from_name": from_name,
        "admin_email": admin_email,
        "use_tls": use_tls,
        "use_ssl": use_ssl,
        "source_host": host_source,
        "source_port": port_source,
        "source_username": username_source,
        "source_password": password_source,
        "source_from_name": from_source,
        "source_admin_email": admin_source,
        "source_tls": tls_source,
        "source_ssl": ssl_source,
        "source_enabled": enabled_source,
    }


def ensure_data_files() -> None:
    if REQUIRE_DB_STORAGE and not db_enabled():
        raise StoragePersistenceError(
            "AURA_REQUIRE_DB está activo, pero no hay DATABASE_URL/NEON_DATABASE_URL configurada."
        )
    DATA_DIR.mkdir(exist_ok=True)
    if db_enabled():
        try:
            db_bootstrap()
        except Exception as exc:
            remember_db_error(exc)
            if REQUIRE_DB_STORAGE:
                raise StoragePersistenceError(
                    f"No se pudo conectar con NEON usando {DATABASE_URL_SOURCE or 'DATABASE_URL'}."
                ) from exc
    UPLOAD_DIR.mkdir(exist_ok=True)

    seed_json_key(EVENTS_PATH, DEFAULT_EVENTS)
    seed_json_key(VIDEOS_PATH, DEFAULT_VIDEOS)
    seed_json_key(APPLICATIONS_PATH, [])
    seed_json_key(SUBMISSIONS_PATH, [])
    seed_json_key(CHATS_PATH, [])
    seed_json_key(SESSIONS_PATH, {})

    enforce_admin_credentials()

    seed_json_key(CONTENT_PATH, DEFAULT_CONTENT)
    seed_json_key(PASSWORD_RESETS_PATH, {})
    seed_json_key(APPLICATION_REVIEW_TOKENS_PATH, {})
    seed_json_key(VISITS_PATH, DEFAULT_VISIT_STATS)


def enforce_admin_credentials() -> dict:
    salt, pw_hash = hash_password(DEFAULT_ADMIN_PASSWORD)
    expected_admin = {
        "username": DEFAULT_ADMIN_USERNAME,
        "salt": salt,
        "hash": pw_hash,
    }
    seed_json_key(SETTINGS_PATH, {"admin": expected_admin})
    settings = load_json(SETTINGS_PATH, {"admin": expected_admin})
    if not isinstance(settings, dict):
        settings = {}
    current_admin = settings.get("admin")
    needs_update = True
    if isinstance(current_admin, dict):
        admin_user = str(current_admin.get("username", "")).strip()
        admin_salt = str(current_admin.get("salt", "")).strip()
        admin_hash = str(current_admin.get("hash", "")).strip()
        if (
            admin_user == DEFAULT_ADMIN_USERNAME
            and verify_password(DEFAULT_ADMIN_PASSWORD, admin_salt, admin_hash)
        ):
            needs_update = False
    if needs_update:
        settings["admin"] = expected_admin
        save_json(SETTINGS_PATH, settings)
    return settings


def copy_default_plan() -> dict:
    return json.loads(json.dumps(DEFAULT_TRAINING_PLAN))


def copy_default_content() -> dict:
    return json.loads(json.dumps(DEFAULT_CONTENT))


def copy_default_visit_stats() -> dict:
    return json.loads(json.dumps(DEFAULT_VISIT_STATS))


def normalize_content(content: dict | None) -> dict:
    default = copy_default_content()
    if not isinstance(content, dict):
        return default

    content = copy.deepcopy(content)
    for section, legacy in LEGACY_PUBLIC_CONTENT.items():
        current = content.get(section)
        if isinstance(legacy, list):
            if current == legacy:
                content[section] = copy.deepcopy(DEFAULT_CONTENT[section])
        elif isinstance(current, dict):
            for key, value in legacy.items():
                if current.get(key) == value:
                    current[key] = copy.deepcopy(DEFAULT_CONTENT[section][key])
    for section, old_path, new_path in (
        ("bio", "FOTOS/bio-creador.jpg", "assets/rafa.webp"),
        ("program", "FOTOS/pino.jpg", "assets/rafa-portada.webp"),
    ):
        if isinstance(content.get(section), dict) and content[section].get("image") == old_path:
            content[section]["image"] = new_path

    if isinstance(content.get("program"), dict) and content["program"].get("image") == "assets/pino.webp":
        content["program"]["image"] = "assets/rafa-portada.webp"

    hero = content.get("hero")
    if isinstance(hero, dict):
        for key in ("eyebrow", "title", "subtitle"):
            if hero.get(key):
                default["hero"][key] = str(hero.get(key))

    stats = content.get("stats")
    if isinstance(stats, list):
        cleaned_stats = []
        for stat in stats:
            if not isinstance(stat, dict):
                continue
            value = str(stat.get("value", "")).strip()
            label = str(stat.get("label", "")).strip()
            if value or label:
                cleaned_stats.append({"value": value, "label": label})
        if cleaned_stats:
            default["stats"] = cleaned_stats

    bio = content.get("bio")
    if isinstance(bio, dict):
        for key in ("eyebrow", "name", "signature", "image", "image_caption"):
            if bio.get(key):
                default["bio"][key] = str(bio.get(key))
        paragraphs = bio.get("paragraphs")
        if isinstance(paragraphs, list):
            cleaned = [str(p).strip() for p in paragraphs if str(p).strip()]
            if cleaned:
                default["bio"]["paragraphs"] = cleaned

    program = content.get("program")
    if isinstance(program, dict):
        for key in ("title", "lead", "highlight_title", "highlight_text", "image", "image_caption"):
            if program.get(key):
                default["program"][key] = str(program.get(key))
        bullets = program.get("bullets")
        if isinstance(bullets, list):
            cleaned = [str(b).strip() for b in bullets if str(b).strip()]
            if cleaned:
                default["program"]["bullets"] = cleaned

    contact = content.get("contact")
    if isinstance(contact, dict):
        for key in ("email", "phone", "city", "instagram"):
            if contact.get(key):
                default["contact"][key] = str(contact.get(key))

    sponsors = content.get("sponsors")
    if isinstance(sponsors, list):
        cleaned = []
        had_vitastrong = False
        for sponsor in sponsors:
            if not isinstance(sponsor, dict):
                continue
            name = str(sponsor.get("name", "")).strip()
            logo = str(sponsor.get("logo", "")).strip()
            url = str(sponsor.get("url", "")).strip()
            name_key = name.lower().replace(" ", "")
            if "vitastrong" in name.lower():
                had_vitastrong = True
                continue
            if name_key in {"pullup&dip", "pullupdip"} and not url:
                url = SPONSOR_PULLUP_URL
            elif name_key == "zumub" and not url:
                url = SPONSOR_ZUMUB_URL
            if name and logo:
                entry = {"name": name, "logo": logo}
                if url:
                    entry["url"] = url
                cleaned.append(entry)
        if had_vitastrong:
            has_pullup = any(
                str(item.get("name", "")).strip().lower().replace(" ", "") in {"pullup&dip", "pullupdip"}
                for item in cleaned
            )
            has_zumub = any(str(item.get("name", "")).strip().lower().replace(" ", "") == "zumub" for item in cleaned)
            if has_pullup and not has_zumub:
                cleaned.append({"name": "ZUMUB", "logo": "LOGOS/zumub.png", "url": SPONSOR_ZUMUB_URL})
        if cleaned:
            default["sponsors"] = cleaned

    return default


def load_content() -> dict:
    return normalize_content(load_json(CONTENT_PATH, DEFAULT_CONTENT))


def normalize_visit_stats(stats: dict | None) -> dict:
    default = copy_default_visit_stats()
    if not isinstance(stats, dict):
        return default

    total_views_raw = stats.get("total_views", stats.get("total", 0))
    unique_visitors_raw = stats.get("unique_visitors", stats.get("unique", 0))
    last_visit_at_raw = stats.get("last_visit_at", 0)

    try:
        default["total_views"] = max(int(total_views_raw), 0)
    except (TypeError, ValueError):
        default["total_views"] = 0
    try:
        default["unique_visitors"] = max(int(unique_visitors_raw), 0)
    except (TypeError, ValueError):
        default["unique_visitors"] = 0
    try:
        default["last_visit_at"] = max(int(last_visit_at_raw), 0)
    except (TypeError, ValueError):
        default["last_visit_at"] = 0

    daily_source = stats.get("daily_views")
    if not isinstance(daily_source, dict):
        daily_source = stats.get("by_day", {})
    if isinstance(daily_source, dict):
        cleaned_daily: dict[str, int] = {}
        for day_key, count in daily_source.items():
            day_text = str(day_key).strip()
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_text):
                continue
            try:
                count_value = int(count)
            except (TypeError, ValueError):
                continue
            if count_value > 0:
                cleaned_daily[day_text] = count_value
        ordered_keys = sorted(cleaned_daily)[-VISIT_HISTORY_DAYS:]
        default["daily_views"] = {key: cleaned_daily[key] for key in ordered_keys}

    if default["unique_visitors"] > default["total_views"]:
        default["unique_visitors"] = default["total_views"]
    return default


def load_visit_stats() -> dict:
    return normalize_visit_stats(load_json(VISITS_PATH, DEFAULT_VISIT_STATS))


def increment_visit_stats(unique_visit: bool) -> dict:
    with VISIT_STATS_LOCK:
        stats = load_visit_stats()
        now_ts = int(time.time())
        today_key = current_site_datetime().strftime("%Y-%m-%d")
        daily_views = dict(stats.get("daily_views", {}))
        daily_views[today_key] = int(daily_views.get(today_key, 0)) + 1
        ordered_keys = sorted(daily_views)[-VISIT_HISTORY_DAYS:]
        stats["daily_views"] = {key: daily_views[key] for key in ordered_keys}
        stats["total_views"] = int(stats.get("total_views", 0)) + 1
        if unique_visit:
            stats["unique_visitors"] = int(stats.get("unique_visitors", 0)) + 1
        stats["last_visit_at"] = now_ts
        save_json(VISITS_PATH, normalize_visit_stats(stats))
        return stats


def format_admin_number(value: int) -> str:
    try:
        return f"{max(int(value), 0):,}".replace(",", ".")
    except (TypeError, ValueError):
        return "0"


def format_visit_timestamp(timestamp) -> str:
    try:
        parsed = int(timestamp)
    except (TypeError, ValueError):
        parsed = 0
    if parsed <= 0:
        return "Sin visitas todavia"
    try:
        return site_datetime_from_timestamp(parsed).strftime("%d/%m/%Y %H:%M")
    except (OSError, OverflowError, ValueError):
        return "Sin visitas todavia"


def normalize_smtp_settings(settings: dict | None) -> dict:
    defaults = smtp_defaults_from_env()
    if not isinstance(settings, dict):
        return defaults
    normalized = defaults.copy()
    for key in ("enabled", "host", "port", "username", "password", "from_name", "admin_email", "use_tls", "use_ssl"):
        if key in settings:
            normalized[key] = settings.get(key)
    if not isinstance(normalized.get("port"), int):
        try:
            normalized["port"] = int(normalized.get("port", 587))
        except (TypeError, ValueError):
            normalized["port"] = 587
    normalized["enabled"] = bool(normalized.get("enabled"))
    normalized["use_tls"] = bool(normalized.get("use_tls"))
    normalized["use_ssl"] = bool(normalized.get("use_ssl"))
    normalized["host"] = str(normalized.get("host", "")).strip()
    normalized["username"] = str(normalized.get("username", "")).strip()
    normalized["password"] = str(normalized.get("password", "")).strip()
    normalized["from_name"] = str(normalized.get("from_name", "")).strip() or "AuraCalistenia"
    normalized["admin_email"] = str(normalized.get("admin_email", "")).strip()
    return normalized


def load_smtp_settings() -> dict:
    # SMTP se gestiona por entorno para no guardar secretos en la app.
    return normalize_smtp_settings(smtp_defaults_from_env())


def smtp_missing_fields(smtp_settings: dict) -> list[str]:
    missing = []
    if not str(smtp_settings.get("host", "")).strip():
        missing.append("AURA_SMTP_HOST")
    if not str(smtp_settings.get("username", "")).strip():
        missing.append("AURA_SMTP_USER")
    if not str(smtp_settings.get("password", "")).strip():
        missing.append("AURA_SMTP_PASS")
    return missing


def normalize_training_block_type(value: str) -> str:
    cleaned = str(value or "").strip().lower()
    aliases = {
        "ss": "superset",
        "superserie": "superset",
        "superset": "superset",
        "emom": "emom",
        "set unbroken": "unbroken",
        "unbroken": "unbroken",
    }
    return aliases.get(cleaned, "")


def normalize_plan_item(item) -> dict:
    if isinstance(item, dict):
        item_type = normalize_training_block_type(item.get("type") or item.get("block_type"))
        if item_type in PLAN_BLOCK_TYPES:
            source_exercises = item.get("exercises")
            if source_exercises is None:
                source_exercises = item.get("items")
            if source_exercises is None:
                source_exercises = item.get("ejercicios")
            exercises = []
            if isinstance(source_exercises, list):
                for sub_item in source_exercises:
                    normalized_sub = normalize_plan_item(sub_item)
                    if normalized_sub and not normalize_training_block_type(normalized_sub.get("type", "")):
                        exercises.append(normalized_sub)
            block_name = str(
                item.get("name")
                or item.get("title")
                or item.get("exercise")
                or ("EMOM" if item_type == "emom" else ("Set unbroken" if item_type == "unbroken" else "Superserie"))
            ).strip()
            return {
                "type": item_type,
                "name": block_name,
                "rounds": str(item.get("rounds", item.get("rondas", ""))).strip(),
                "duration": str(item.get("duration", item.get("duration_minutes", item.get("duracion_minutos", "")))).strip(),
                "interval": str(item.get("interval", item.get("each", item.get("cada", "")))).strip(),
                "rest_between": str(item.get("rest_between", item.get("descanso_entre_series", ""))).strip(),
                "rest_after": str(item.get("rest_after", item.get("descanso_final", ""))).strip(),
                "notes": str(item.get("notes", item.get("comentario_prof", ""))).strip(),
                "exercises": exercises,
            }

        rest_value = str(item.get("rest", "")).strip()
        if not rest_value:
            rest_value = str(item.get("accessories", "")).strip()
        status_value = str(item.get("status", "")).strip()
        if status_value not in {"done", "missed", ""}:
            status_value = ""
        return {
            "exercise": str(item.get("exercise", "")).strip(),
            "sets": str(item.get("sets", "")).strip(),
            "reps": str(item.get("reps", "")).strip(),
            "weight": str(item.get("weight", "")).strip(),
            "rest": rest_value,
            "notes": str(item.get("notes", "")).strip(),
            "status": status_value,
            "status_note": str(item.get("status_note", item.get("result_note", ""))).strip(),
            "student_note": str(item.get("student_note", item.get("feedback", ""))).strip(),
        }
    text = str(item).strip()
    if not text:
        return {}
    return {
        "exercise": text,
        "sets": "",
        "reps": "",
        "weight": "",
        "rest": "",
        "notes": "",
        "status": "",
        "status_note": "",
        "student_note": "",
    }


def normalize_plan_day(day) -> dict:
    items_source = []
    title = ""
    rest_flag = False
    status = ""
    status_note = ""
    feedback = ""
    if isinstance(day, dict):
        title = str(day.get("title", "")).strip()
        rest_flag = bool(day.get("rest", False))
        status = str(day.get("status", "")).strip()
        status_note = str(day.get("status_note", "")).strip()
        feedback = str(day.get("feedback", "")).strip()
        items = day.get("items")
        if isinstance(items, list):
            items_source = items
        else:
            items_source = [day]
    elif isinstance(day, list):
        items_source = day
    elif day is not None:
        items_source = [day]
    normalized_items = []
    for item in items_source:
        normalized = normalize_plan_item(item)
        if normalized and (
            normalized.get("exercise")
            or normalize_training_block_type(normalized.get("type", "")) in PLAN_BLOCK_TYPES
        ):
            normalized_items.append(normalized)
    return {
        "title": title,
        "rest": rest_flag,
        "items": normalized_items,
        "status": status,
        "status_note": status_note,
        "feedback": feedback,
    }


def is_legacy_default_week(week: dict | None) -> bool:
    if not isinstance(week, dict):
        return False
    return str(week.get("title", "")).strip() in LEGACY_DEFAULT_WEEK_TITLES


def normalize_plan(plan: dict | None) -> dict:
    default = copy_default_plan()
    if not isinstance(plan, dict):
        plan = {}
    weeks = plan.get("weeks")
    if not isinstance(weeks, list):
        weeks = []
    plan_title = str(plan.get("title", default.get("title", "")) or "").strip()
    if plan_title == LEGACY_DEFAULT_PLAN_TITLE:
        plan_title = ""
    normalized = {
        "title": plan_title,
        "weeks": [],
    }
    week_count = max(4, len(weeks))
    for index in range(week_count):
        source_week = weeks[index] if index < len(weeks) and isinstance(weeks[index], dict) else {}
        if is_legacy_default_week(source_week):
            source_week = {}
        title = str(source_week.get("title", "") or "").strip()
        summary = str(source_week.get("summary", "")).strip()
        days = source_week.get("days")
        if not isinstance(days, list):
            days = []
        normalized_days = []
        day_count = max(7, len(days))
        for day_index in range(day_count):
            day_source = days[day_index] if day_index < len(days) else None
            normalized_days.append(normalize_plan_day(day_source))
        normalized["weeks"].append({"title": title, "summary": summary, "days": normalized_days})
    return normalized


def ensure_application_fields(applications: list[dict]) -> list[dict]:
    changed = False
    for app in applications:
        if "approved" not in app:
            app["approved"] = False
            changed = True
        if not isinstance(app.get("approved"), bool):
            app["approved"] = bool(app.get("approved"))
            changed = True
        if "goal" not in app:
            app["goal"] = ""
            changed = True
        if "concerns" not in app:
            app["concerns"] = ""
            changed = True
        normalized_plan = normalize_plan(app.get("plan"))
        if app.get("plan") != normalized_plan:
            app["plan"] = normalized_plan
            changed = True
    if changed:
        save_json(APPLICATIONS_PATH, applications)
    return applications


def load_applications() -> list[dict]:
    return ensure_application_fields(load_json(APPLICATIONS_PATH, []))


def load_submissions() -> list[dict]:
    data = load_json(SUBMISSIONS_PATH, [])
    return data if isinstance(data, list) else []


def clean_sessions(sessions: dict) -> dict:
    now = time.time()
    return {token: data for token, data in sessions.items() if data.get("expires", 0) > now}


def clean_password_resets(tokens: dict) -> dict:
    now = int(time.time())
    cleaned: dict[str, dict] = {}
    for raw_token, data in (tokens or {}).items():
        if not isinstance(data, dict):
            continue
        token = str(raw_token).strip()
        username = str(data.get("username", "")).strip()
        email = str(data.get("email", "")).strip().lower()
        try:
            expires_at = int(data.get("expires_at", 0) or 0)
        except (TypeError, ValueError):
            expires_at = 0
        if not token or not username or not email or expires_at <= now:
            continue
        cleaned[token] = {
            "username": username,
            "email": email,
            "expires_at": expires_at,
        }
    return cleaned


def load_password_resets() -> dict[str, dict]:
    stored = load_json(PASSWORD_RESETS_PATH, {})
    if not isinstance(stored, dict):
        stored = {}
    cleaned = clean_password_resets(stored)
    if cleaned != stored:
        save_json(PASSWORD_RESETS_PATH, cleaned)
    return cleaned


def create_password_reset_token(username: str, email: str) -> str:
    tokens = load_password_resets()
    username_key = username.strip().lower()
    email_key = email.strip().lower()
    for token, record in list(tokens.items()):
        if (
            str(record.get("username", "")).strip().lower() == username_key
            and str(record.get("email", "")).strip().lower() == email_key
        ):
            tokens.pop(token, None)
    token = secrets.token_urlsafe(32)
    tokens[token] = {
        "username": username.strip(),
        "email": email.strip().lower(),
        "expires_at": int(time.time()) + RESET_TOKEN_TTL,
    }
    save_json(PASSWORD_RESETS_PATH, tokens)
    return token


def peek_password_reset_token(token: str) -> dict | None:
    if not token:
        return None
    tokens = load_password_resets()
    return tokens.get(token.strip())


def consume_password_reset_token(token: str) -> dict | None:
    if not token:
        return None
    tokens = load_password_resets()
    payload = tokens.pop(token.strip(), None)
    save_json(PASSWORD_RESETS_PATH, tokens)
    return payload


def clean_application_review_tokens(tokens: dict) -> dict[str, dict]:
    now = int(time.time())
    cleaned: dict[str, dict] = {}
    for raw_token, data in (tokens or {}).items():
        if not isinstance(data, dict):
            continue
        token = str(raw_token).strip()
        app_id = str(data.get("app_id", "")).strip()
        try:
            expires_at = int(data.get("expires_at", 0) or 0)
        except (TypeError, ValueError):
            expires_at = 0
        if not token or not app_id or expires_at <= now:
            continue
        used = bool(data.get("used", False))
        used_decision = str(data.get("used_decision", "")).strip().lower()
        try:
            used_at = int(data.get("used_at", 0) or 0)
        except (TypeError, ValueError):
            used_at = 0
        record = {
            "app_id": app_id,
            "expires_at": expires_at,
            "used": used,
        }
        if used_decision in {"approved", "rejected"}:
            record["used_decision"] = used_decision
        if used and used_at > 0:
            record["used_at"] = used_at
        cleaned[token] = record
    return cleaned


def load_application_review_tokens() -> dict[str, dict]:
    stored = load_json(APPLICATION_REVIEW_TOKENS_PATH, {})
    if not isinstance(stored, dict):
        stored = {}
    cleaned = clean_application_review_tokens(stored)
    if cleaned != stored:
        save_json(APPLICATION_REVIEW_TOKENS_PATH, cleaned)
    return cleaned


def create_application_review_token(app_id: str) -> str:
    app_key = str(app_id or "").strip()
    if not app_key:
        return ""
    tokens = load_application_review_tokens()
    for token, record in list(tokens.items()):
        if str(record.get("app_id", "")).strip() == app_key:
            tokens.pop(token, None)
    token = secrets.token_urlsafe(32)
    tokens[token] = {
        "app_id": app_key,
        "expires_at": int(time.time()) + APPLICATION_REVIEW_TOKEN_TTL,
        "used": False,
    }
    save_json(APPLICATION_REVIEW_TOKENS_PATH, tokens)
    return token


def peek_application_review_token(token: str) -> dict | None:
    token_key = str(token or "").strip()
    if not token_key:
        return None
    tokens = load_application_review_tokens()
    payload = tokens.get(token_key)
    return payload if isinstance(payload, dict) else None


def mark_application_review_token_used(token: str, decision: str) -> dict | None:
    token_key = str(token or "").strip()
    if not token_key:
        return None
    decision_key = str(decision or "").strip().lower()
    tokens = load_application_review_tokens()
    payload = tokens.get(token_key)
    if not isinstance(payload, dict):
        return None
    payload["used"] = True
    if decision_key in {"approved", "rejected"}:
        payload["used_decision"] = decision_key
    payload["used_at"] = int(time.time())
    tokens[token_key] = payload
    save_json(APPLICATION_REVIEW_TOKENS_PATH, tokens)
    return payload


def normalize_application_decision(value: str) -> str:
    decision = str(value or "").strip().lower()
    if decision in {"approve", "approved"}:
        return "approved"
    if decision in {"reject", "rejected"}:
        return "rejected"
    return ""


def create_session(username: str, role: str) -> str:
    sessions = load_json(SESSIONS_PATH, {})
    if not isinstance(sessions, dict):
        sessions = {}
    sessions = clean_sessions(sessions)
    token = secrets.token_urlsafe(32)
    sessions[token] = {"user": username, "role": role, "expires": time.time() + SESSION_TTL}
    save_json(SESSIONS_PATH, sessions)
    return token


def delete_session(token: str) -> None:
    sessions = load_json(SESSIONS_PATH, {})
    if not isinstance(sessions, dict):
        sessions = {}
    if token in sessions:
        sessions.pop(token, None)
        save_json(SESSIONS_PATH, sessions)


def get_session_user(cookie_header: str | None, cookie_name: str, role: str | None = None) -> str | None:
    if not cookie_header:
        return None
    cookies = {}
    for part in cookie_header.split(";"):
        if "=" in part:
            key, value = part.split("=", 1)
            cookies[key.strip()] = value.strip()
    token = cookies.get(cookie_name)
    if not token:
        return None
    raw_sessions = load_json(SESSIONS_PATH, {})
    if not isinstance(raw_sessions, dict):
        raw_sessions = {}
    sessions = clean_sessions(raw_sessions)
    data = sessions.get(token)
    if not data:
        return None
    if role and data.get("role") != role:
        return None
    return data.get("user")


def get_cookie_token(cookie_header: str | None, cookie_name: str) -> str | None:
    if not cookie_header:
        return None
    for part in cookie_header.split(";"):
        if part.strip().startswith(f"{cookie_name}="):
            return part.strip().split("=", 1)[1]
    return None


def strip_fallback_blocks(content: str, key: str) -> str:
    start = f"<!-- FALLBACK_{key}_START -->"
    end = f"<!-- FALLBACK_{key}_END -->"
    while True:
        start_index = content.find(start)
        if start_index == -1:
            break
        end_index = content.find(end, start_index + len(start))
        if end_index == -1:
            break
        content = content[:start_index] + content[end_index + len(end):]
    return content


def render_template(path: Path, replacements: dict[str, str]) -> str:
    cache_key = str(path.resolve())
    try:
        modified_at = path.stat().st_mtime
    except OSError:
        modified_at = 0
    with TEMPLATE_CACHE_LOCK:
        cached = TEMPLATE_CACHE.get(cache_key)
        if cached and cached[0] == modified_at:
            content = cached[1]
        else:
            content = path.read_text(encoding="utf-8")
            TEMPLATE_CACHE[cache_key] = (modified_at, content)
    for key, value in replacements.items():
        token = "{{" + key + "}}"
        content = content.replace(f"<!-- {token} -->", value)
        content = content.replace(f"<!--{token}-->", value)
        content = content.replace(token, value)
        content = strip_fallback_blocks(content, key)
    return content


def build_form_alert(query: dict[str, list[str]]) -> str:
    status = (query.get("status") or [""])[0]
    message = (query.get("message") or [""])[0]
    if not status:
        return ""
    if status == "ok":
        text = "Solicitud recibida. La revisaremos y te contactaremos pronto."
        level = "success"
    elif status == "smtp_disabled":
        text = "Solicitud guardada. El envío automático de correos está desactivado temporalmente."
        level = "error"
    elif status == "smtp_incomplete":
        text = "Solicitud guardada. Falta completar la configuración de correo."
        level = "error"
    elif status == "smtp_error":
        text = "Solicitud guardada, pero no se pudo enviar el correo automático en este momento."
        level = "error"
    else:
        text = message or "No se pudo enviar la solicitud."
        level = "error"
    return f'<div class="form-alert {level}">{html.escape(text)}</div>'


def build_admin_alert(query: dict[str, list[str]]) -> str:
    status = (query.get("admin_status") or query.get("status") or [""])[0]
    if not status:
        return ""
    if status == "error":
        return '<div class="form-alert error">No se pudo completar la operación.</div>'
    messages = {
        "event_added": "Evento guardado.",
        "event_updated": "Competición actualizada.",
        "event_deleted": "Evento eliminado.",
        "event_moved": "Orden de competiciones actualizado.",
        "app_approved": "Usuario aprobado.",
        "app_approved_mail_queued": "Usuario aprobado. Enviando correo de confirmación en segundo plano.",
        "app_approved_mail_ok": "Usuario aprobado y correo de confirmación enviado.",
        "app_approved_mail_fail": "Usuario aprobado, pero no se pudo enviar el correo de confirmación.",
        "app_deleted": "Solicitud eliminada.",
        "app_deleted_mail_queued": "Solicitud rechazada. Enviando correo al usuario en segundo plano.",
        "app_deleted_mail_ok": "Solicitud rechazada y correo enviado al usuario.",
        "app_deleted_mail_fail": "Solicitud rechazada, pero no se pudo enviar el correo al usuario.",
        "video_added": "Vídeo guardado.",
        "video_updated": "Vídeo actualizado.",
        "video_deleted": "Vídeo eliminado.",
        "video_moved": "Orden de vídeos actualizado.",
        "plan_saved": "Plan de entrenamiento actualizado.",
        "comment_added": "Comentario enviado.",
        "submission_deleted": "Envío eliminado.",
        "content_saved": "Contenido web actualizado.",
        "client_added": "Alumno creado.",
        "client_added_active_mail_queued": "Alumno creado y activado. Enviando correo de acceso en segundo plano.",
        "client_added_active_mail_fail": "Alumno creado y activado, pero no se pudo iniciar el envío del correo (revisa SMTP).",
        "client_duplicated": "Alumno duplicado.",
        "client_exists": "Ese usuario ya existe.",
        "harbiz_imported": "Importación Harbiz completada.",
        "harbiz_empty": "El CSV Harbiz no tenía alumnos válidos.",
        "training_pdf_imported": "Entrenamiento importado.",
        "training_file_imported": "Entrenamiento importado.",
        "training_pdf_error": "No se pudo interpretar el archivo. Revisa la plantilla estructurada.",
        "training_file_error": "No se pudo interpretar el archivo. Revisa la plantilla estructurada.",
        "pdf_dependency_missing": "Falta la dependencia de PDF en el servidor. Revisa requirements y redeploy.",
        "spreadsheet_dependency_missing": "Falta la dependencia de Excel en el servidor. Revisa requirements y redeploy.",
        "comments_pdf_error": "No se pudo generar el informe semanal en PDF.",
        "smtp_test_ok": "Prueba SMTP enviada correctamente.",
        "smtp_test_disabled": "SMTP desactivado. Activa AURA_SMTP_ENABLED o define credenciales.",
        "smtp_test_incomplete": "SMTP incompleto. Faltan variables HOST/USER/PASS.",
        "smtp_test_failed": "La prueba SMTP falló. Revisa el detalle técnico en la tarjeta Estado SMTP.",
    }
    if status not in messages:
        return ""
    text = messages[status]
    return f'<div class="form-alert success">{html.escape(text)}</div>'


def resolve_admin_section(query: dict[str, list[str]]) -> str:
    section = str((query.get("admin_section") or [""])[0]).strip().lower()
    if section in {"inicio", "portal"}:
        return section
    plan_user = str((query.get("plan_user") or [""])[0]).strip()
    if plan_user:
        return "portal"
    return "inicio"


def build_access_alert(status: str, role: str) -> str:
    if not status or not status.startswith(f"{role}_"):
        return ""
    messages = {
        "user_ok": ("success", "Acceso correcto. Bienvenido."),
        "user_error": ("error", "Usuario o contraseña incorrectos."),
        "user_pending": ("error", "Tu cuenta aún no está activa."),
        "user_missing": ("error", "Completa usuario y contraseña."),
        "user_logout": ("success", "Sesión cerrada."),
        "user_submit_ok": ("success", "Vídeo enviado. Recibirás feedback."),
        "user_submit_error": ("error", "No se pudo enviar el vídeo."),
        "user_upload_disabled": ("error", "La subida de archivos para alumnos está desactivada."),
        "user_reset_missing": ("error", "Completa usuario y email para recuperar tu acceso."),
        "user_reset_sent": ("success", "Si los datos coinciden, te hemos enviado un enlace de restablecimiento."),
        "user_reset_smtp": ("error", "No se pudo enviar el email de recuperación en este momento."),
        "user_reset_smtp_disabled": (
            "error",
            "No se pudo enviar el email: el envío automático está desactivado temporalmente.",
        ),
        "user_reset_smtp_incomplete": (
            "error",
            "No se pudo enviar el email: la configuración de correo no está completa.",
        ),
        "user_reset_smtp_failed": (
            "error",
            "No se pudo enviar el email de recuperación por un error temporal de correo.",
        ),
        "user_reset_invalid": ("error", "El enlace de recuperación no es válido o ha caducado."),
        "user_reset_mismatch": ("error", "Las contraseñas no coinciden o están vacías."),
        "user_reset_done": ("success", "Contraseña actualizada. Ya puedes iniciar sesión."),
        "admin_ok": ("success", "Sesión admin activa."),
        "admin_error": ("error", "Credenciales admin incorrectas."),
        "admin_logout": ("success", "Sesión cerrada."),
    }
    level, text = messages.get(status, ("success", "Acceso actualizado."))
    return f'<div class="form-alert {level}">{html.escape(text)}</div>'


def find_application(applications: list[dict], username: str) -> dict | None:
    target = username.strip().lower()
    for app in applications:
        if app.get("username", "").strip().lower() == target:
            return app
    return None


def render_application_list(applications: list[dict]) -> str:
    items = []
    for index, app in enumerate(applications):
        raw_id = str(app.get("id", ""))
        app_id = html.escape(raw_id)
        raw_username = str(app.get("username", ""))
        username = html.escape(raw_username)
        raw_email = str(app.get("email", ""))
        email = html.escape(raw_email)
        skill = html.escape(str(app.get("skill", "")))
        level = html.escape(str(app.get("level", "")))
        goal = html.escape(str(app.get("goal", "")))
        concerns = html.escape(str(app.get("concerns", "")))
        approved = bool(app.get("approved"))
        status = "Activo" if approved else "Pendiente"
        actions = []
        plan_href = (
            f"/admin?admin_section=portal&plan_user={urllib.parse.quote(raw_username)}#plan"
        )
        actions.append(f'<a class="btn glass primary small" href="{plan_href}">Ver alumno</a>')
        if not approved:
            actions.append(
                "\n".join(
                    [
                        "  <form class=\"admin-inline-form\" action=\"/admin/applications/approve\" method=\"post\">",
                        f"    <input type=\"hidden\" name=\"id\" value=\"{app_id}\">",
                        "    <button class=\"btn glass primary small\" type=\"submit\">Aprobar</button>",
                        "  </form>",
                    ]
                )
            )
        actions.append(
            "\n".join(
                [
                    "  <form class=\"admin-inline-form\" action=\"/admin/clients/duplicate\" method=\"post\">",
                    f"    <input type=\"hidden\" name=\"id\" value=\"{app_id}\">",
                    "    <button class=\"btn glass ghost small\" type=\"submit\">Duplicar</button>",
                    "  </form>",
                ]
            )
        )
        actions.append(
            "\n".join(
                [
                    "  <form class=\"admin-inline-form\" action=\"/admin/applications/delete\" method=\"post\">",
                    f"    <input type=\"hidden\" name=\"id\" value=\"{app_id}\">",
                    "    <button class=\"btn glass ghost small\" type=\"submit\">Rechazar</button>",
                    "  </form>",
                ]
            )
        )
        search_blob = " ".join([raw_username, raw_email, str(app.get("skill", "")), raw_id]).lower()
        meta = []
        if skill:
            meta.append(f"Skill: {skill}")
        if goal:
            meta.append(f"Objetivo: {goal}")
        if level:
            meta.append(f"Nivel: {level}")
        meta.append(f"Estado: {status}")
        summary = " · ".join(meta) if meta else status
        detail_lines = [
            f"      <span>ID {app_id}</span>",
            f"      <span>Email: {email}</span>",
            f"      <span>Estado: {status}</span>",
        ]
        if skill:
            detail_lines.append(f"      <span>Skill: {skill}</span>")
        if goal:
            detail_lines.append(f"      <span>Objetivo: {goal}</span>")
        if level:
            detail_lines.append(f"      <span>Nivel: {level}</span>")
        if concerns:
            detail_lines.append(f"      <span>Inquietudes: {concerns}</span>")
        open_attr = " open" if index == 0 else ""
        items.append(
            "\n".join(
                [
                    f'<li class="admin-item admin-edit-item admin-collapsible-item student-item" data-search="{html.escape(search_blob)}">',
                    f'  <details class="admin-collapsible"{open_attr}>',
                    '    <summary class="admin-collapsible-summary">',
                    '      <div class="admin-collapsible-main">',
                    f"        <strong>{username}</strong>",
                    f"        <span>{summary}</span>",
                    "      </div>",
                    f'      <span class="admin-collapsible-tag">{status}</span>',
                    "    </summary>",
                    '    <div class="admin-collapsible-content">',
                    "      <div>",
                    "\n".join(detail_lines),
                    "      </div>",
                    f"      <div class=\"admin-actions\">{''.join(actions)}</div>",
                    "    </div>",
                    "  </details>",
                    "</li>",
                ]
            )
        )
    return "\n".join(items) if items else "<li class=\"admin-item\">Sin solicitudes.</li>"


def format_date(value: int | float | str) -> str:
    try:
        timestamp = int(value)
    except (TypeError, ValueError):
        return ""
    return site_datetime_from_timestamp(timestamp).strftime("%d-%m-%Y")


def format_datetime(value: int | float | str) -> str:
    try:
        timestamp = int(value)
    except (TypeError, ValueError):
        return ""
    return site_datetime_from_timestamp(timestamp).strftime("%d-%m %H:%M")


def compute_day_progress(day: dict) -> dict:
    items = day.get("items") if isinstance(day, dict) else []
    if not isinstance(items, list):
        items = []
    done = 0
    missed = 0
    total = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        if normalize_training_block_type(item.get("type", "")) in PLAN_BLOCK_TYPES:
            exercises = item.get("exercises")
            if not isinstance(exercises, list):
                continue
            for sub_item in exercises:
                if not isinstance(sub_item, dict) or not str(sub_item.get("exercise", "")).strip():
                    continue
                total += 1
                status = str(sub_item.get("status", "")).strip()
                if status == "done":
                    done += 1
                elif status == "missed":
                    missed += 1
            continue
        if not str(item.get("exercise", "")).strip():
            continue
        total += 1
        status = str(item.get("status", "")).strip()
        if status == "done":
            done += 1
        elif status == "missed":
            missed += 1
    pending = max(total - done - missed, 0)
    done_pct = int(round((done / total) * 100)) if total else 0
    missed_pct = int(round((missed / total) * 100)) if total else 0
    pending_pct = max(0, 100 - done_pct - missed_pct) if total else 0
    return {
        "total": total,
        "done": done,
        "missed": missed,
        "pending": pending,
        "done_pct": done_pct,
        "missed_pct": missed_pct,
        "pending_pct": pending_pct,
    }


def compute_week_progress(week: dict) -> dict:
    days = week.get("days") if isinstance(week, dict) else []
    if not isinstance(days, list):
        days = []
    done = 0
    missed = 0
    pending = 0
    total = 0
    for day in days:
        day_stats = compute_day_progress(day)
        total += day_stats["total"]
        done += day_stats["done"]
        missed += day_stats["missed"]
        pending += day_stats["pending"]
    done_pct = int(round((done / total) * 100)) if total else 0
    missed_pct = int(round((missed / total) * 100)) if total else 0
    pending_pct = max(0, 100 - done_pct - missed_pct) if total else 0
    return {
        "total": total,
        "done": done,
        "missed": missed,
        "pending": pending,
        "done_pct": done_pct,
        "missed_pct": missed_pct,
        "pending_pct": pending_pct,
    }


def build_progress_payload(plan: dict) -> dict:
    normalized = normalize_plan(plan)
    week_payload = []
    for index, week in enumerate(normalized.get("weeks", []), start=1):
        stats = compute_week_progress(week)
        week_payload.append(
            {
                "week": index,
                "title": week.get("title") or f"Semana {index}",
                **stats,
            }
        )
    return {"weeks": week_payload}


def iter_week_exercise_rows(week: dict) -> list[dict]:
    rows = []
    days = week.get("days") if isinstance(week, dict) else []
    if not isinstance(days, list):
        return rows
    for day_index, day in enumerate(days, start=1):
        if not isinstance(day, dict):
            continue
        day_title = str(day.get("title", "")).strip() or f"Día {day_index}"
        items = day.get("items")
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            item_type = normalize_training_block_type(item.get("type", ""))
            if item_type in PLAN_BLOCK_TYPES:
                block_label = "EMOM" if item_type == "emom" else ("Set unbroken" if item_type == "unbroken" else "Superserie")
                block_name = str(item.get("name", "")).strip() or block_label
                exercises = item.get("exercises")
                if not isinstance(exercises, list):
                    exercises = []
                for sub_item in exercises:
                    if not isinstance(sub_item, dict):
                        continue
                    rows.append({"day": day_title, "block": f"{block_label}: {block_name}", "item": sub_item})
                continue
            rows.append({"day": day_title, "block": "", "item": item})
    return rows


def _pdf_text(value, fallback: str = "-") -> str:
    cleaned = str(value or "").strip()
    return html.escape(cleaned or fallback).replace("\n", "<br/>")


def _exercise_prescription(item: dict) -> str:
    fields = [
        ("Series", item.get("sets", "")),
        ("Repeticiones", item.get("reps", "")),
        ("Peso", item.get("weight", "")),
        ("Descanso", item.get("rest", "")),
    ]
    return "<br/>".join(
        f"<b>{label}:</b> {_pdf_text(value)}"
        for label, value in fields
        if str(value or "").strip()
    ) or "Trabajo técnico"


def _block_prescription(item: dict) -> str:
    item_type = normalize_training_block_type(item.get("type", ""))
    if item_type == "emom":
        fields = [
            ("Duración", item.get("duration", "")),
            ("Intervalo", item.get("interval", "")),
            ("Descanso final", item.get("rest_after", "")),
        ]
    elif item_type == "unbroken":
        fields = [
            ("Rondas", item.get("rounds", "")),
            ("Objetivo", item.get("rest_between", "")),
            ("Descanso final", item.get("rest_after", "")),
        ]
    else:
        fields = [
            ("Rondas", item.get("rounds", "")),
            ("Descanso entre series", item.get("rest_between", "")),
            ("Descanso final", item.get("rest_after", "")),
        ]
    values = [f"{label}: {str(value).strip()}" for label, value in fields if str(value or "").strip()]
    return " · ".join(values)


def build_week_report_pdf(application: dict, week_number: int) -> bytes:
    """Build the student's complete weekly training report as a PDF."""
    if SimpleDocTemplate is None:
        raise RuntimeError("ReportLab no está disponible")
    plan = normalize_plan(application.get("plan"))
    weeks = plan.get("weeks", [])
    week_index = week_number - 1
    if week_index < 0 or week_index >= len(weeks):
        raise IndexError("Semana fuera de rango")
    week = weeks[week_index]
    stats = compute_week_progress(week)
    student_name = str(application.get("name") or application.get("username") or "Alumno").strip()
    week_title = str(week.get("title", "")).strip() or f"Semana {week_number}"

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=14 * mm,
        leftMargin=14 * mm,
        topMargin=15 * mm,
        bottomMargin=17 * mm,
        title=f"Informe semanal de {student_name} - {week_title}",
        author="Aura Calistenia",
    )
    base_styles = getSampleStyleSheet()
    green = colors.HexColor("#0B7A5A")
    dark_green = colors.HexColor("#193F31")
    cream = colors.HexColor("#F7F8F2")
    pale_green = colors.HexColor("#EAF0E5")
    muted = colors.HexColor("#53695A")
    line = colors.HexColor("#D4DED1")

    styles = {
        "brand": ParagraphStyle(
            "AuraBrand", parent=base_styles["Normal"], fontName="Helvetica-Bold",
            fontSize=10, leading=12, textColor=green, spaceAfter=5,
        ),
        "title": ParagraphStyle(
            "AuraTitle", parent=base_styles["Title"], fontName="Helvetica-Bold",
            fontSize=24, leading=27, textColor=dark_green, alignment=0, spaceAfter=7,
        ),
        "subtitle": ParagraphStyle(
            "AuraSubtitle", parent=base_styles["Normal"], fontSize=9.5,
            leading=13, textColor=muted, spaceAfter=12,
        ),
        "section": ParagraphStyle(
            "AuraSection", parent=base_styles["Heading2"], fontName="Helvetica-Bold",
            fontSize=14, leading=17, textColor=dark_green, spaceBefore=12, spaceAfter=7,
        ),
        "day": ParagraphStyle(
            "AuraDay", parent=base_styles["Heading3"], fontName="Helvetica-Bold",
            fontSize=11.5, leading=14, textColor=green, spaceBefore=11, spaceAfter=4,
        ),
        "body": ParagraphStyle(
            "AuraBody", parent=base_styles["BodyText"], fontSize=8.5,
            leading=11.5, textColor=dark_green,
        ),
        "small": ParagraphStyle(
            "AuraSmall", parent=base_styles["BodyText"], fontSize=7.5,
            leading=10, textColor=dark_green,
        ),
        "label": ParagraphStyle(
            "AuraLabel", parent=base_styles["BodyText"], fontName="Helvetica-Bold",
            fontSize=7.4, leading=9, textColor=colors.white,
        ),
    }

    def draw_footer(canvas, current_doc) -> None:
        canvas.saveState()
        canvas.setStrokeColor(line)
        canvas.line(14 * mm, 11 * mm, A4[0] - 14 * mm, 11 * mm)
        canvas.setFillColor(muted)
        canvas.setFont("Helvetica", 7.5)
        canvas.drawString(14 * mm, 7 * mm, "Aura Calistenia · Informe de seguimiento")
        canvas.drawRightString(A4[0] - 14 * mm, 7 * mm, f"Página {current_doc.page}")
        canvas.restoreState()

    story = [
        Paragraph("AURA CALISTENIA", styles["brand"]),
        Paragraph("Informe semanal de entrenamiento", styles["title"]),
        Paragraph(
            f"<b>Alumno:</b> {_pdf_text(student_name)} &nbsp;&nbsp; "
            f"<b>Semana:</b> {week_number} · {_pdf_text(week_title)}<br/>"
            f"<b>Objetivo:</b> {_pdf_text(application.get('goal'), 'No indicado')} &nbsp;&nbsp; "
            f"<b>Skill:</b> {_pdf_text(application.get('skill'), 'No indicada')}",
            styles["subtitle"],
        ),
        HRFlowable(width="100%", thickness=1, color=line, spaceAfter=10),
    ]

    summary_data = [
        [Paragraph("COMPLETADOS", styles["label"]), Paragraph("FALLADOS", styles["label"]), Paragraph("PENDIENTES", styles["label"]), Paragraph("CUMPLIMIENTO", styles["label"])],
        [
            Paragraph(f"<b>{stats['done']}</b> de {stats['total']}", styles["body"]),
            Paragraph(f"<b>{stats['missed']}</b> de {stats['total']}", styles["body"]),
            Paragraph(f"<b>{stats['pending']}</b> de {stats['total']}", styles["body"]),
            Paragraph(f"<b>{stats['done_pct']}%</b>", styles["body"]),
        ],
    ]
    summary_table = Table(summary_data, colWidths=[45 * mm] * 4)
    summary_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), green),
        ("BACKGROUND", (0, 1), (-1, 1), cream),
        ("BOX", (0, 0), (-1, -1), 0.5, line),
        ("INNERGRID", (0, 0), (-1, -1), 0.35, line),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.extend([summary_table, Paragraph("Detalle por día", styles["section"])])

    days = week.get("days") if isinstance(week.get("days"), list) else []
    for day_index, day in enumerate(days, start=1):
        if not isinstance(day, dict) or not plan_day_has_content(day):
            continue
        day_title = str(day.get("title", "")).strip() or DAY_LABELS[(day_index - 1) % len(DAY_LABELS)]
        day_stats = compute_day_progress(day)
        story.append(Paragraph(
            f"Día {day_index} · {_pdf_text(day_title)} &nbsp; "
            f"<font color='#53695A'>{day_stats['done']} completados · {day_stats['missed']} fallados · {day_stats['pending']} pendientes</font>",
            styles["day"],
        ))
        day_feedback = str(day.get("feedback", "")).strip()
        day_status_note = str(day.get("status_note", "")).strip()
        if day_feedback or day_status_note:
            feedback_parts = []
            if day_feedback:
                feedback_parts.append(f"<b>Feedback del día:</b> {_pdf_text(day_feedback)}")
            if day_status_note:
                feedback_parts.append(f"<b>Incidencias:</b> {_pdf_text(day_status_note)}")
            story.append(Paragraph("<br/>".join(feedback_parts), styles["body"]))
            story.append(Spacer(1, 5))

        exercise_rows = [[
            Paragraph("ESTADO", styles["label"]),
            Paragraph("EJERCICIO", styles["label"]),
            Paragraph("TRABAJO INDICADO", styles["label"]),
            Paragraph("REGISTRO DEL ALUMNO", styles["label"]),
        ]]
        items = day.get("items") if isinstance(day.get("items"), list) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            item_type = normalize_training_block_type(item.get("type", ""))
            if item_type in PLAN_BLOCK_TYPES:
                block_label = "EMOM" if item_type == "emom" else ("Set unbroken" if item_type == "unbroken" else "Superserie")
                block_name = str(item.get("name", "")).strip() or block_label
                block_meta = _block_prescription(item)
                sub_items = item.get("exercises") if isinstance(item.get("exercises"), list) else []
            else:
                block_label = ""
                block_name = ""
                block_meta = ""
                sub_items = [item]
            for sub_item in sub_items:
                if not isinstance(sub_item, dict) or not str(sub_item.get("exercise", "")).strip():
                    continue
                status_label, status_class = portal_item_status(sub_item)
                status_color = "#0B7A5A" if status_class == "done" else ("#A4453C" if status_class == "missed" else "#53695A")
                exercise_name = _pdf_text(sub_item.get("exercise"))
                if block_label:
                    exercise_name = f"<b>{_pdf_text(block_label)} · {_pdf_text(block_name)}</b><br/>{exercise_name}"
                    if block_meta:
                        exercise_name += f"<br/><font color='#53695A'>{_pdf_text(block_meta)}</font>"
                trainer_note = str(sub_item.get("notes", "")).strip()
                prescription = _exercise_prescription(sub_item)
                if trainer_note:
                    prescription += f"<br/><b>Nota del entrenador:</b> {_pdf_text(trainer_note)}"
                student_parts = []
                if str(sub_item.get("student_note", "")).strip():
                    student_parts.append(f"<b>Sensaciones / cargas:</b> {_pdf_text(sub_item.get('student_note'))}")
                if str(sub_item.get("status_note", "")).strip():
                    student_parts.append(f"<b>Motivo o incidencia:</b> {_pdf_text(sub_item.get('status_note'))}")
                exercise_rows.append([
                    Paragraph(f"<font color='{status_color}'><b>{_pdf_text(status_label)}</b></font>", styles["small"]),
                    Paragraph(exercise_name, styles["small"]),
                    Paragraph(prescription, styles["small"]),
                    Paragraph("<br/>".join(student_parts) if student_parts else "Sin observaciones", styles["small"]),
                ])
        if len(exercise_rows) == 1:
            rest_text = "Día de descanso o movilidad." if day.get("rest") else "No hay ejercicios registrados."
            story.append(Paragraph(rest_text, styles["body"]))
        else:
            exercise_table = Table(exercise_rows, colWidths=[25 * mm, 49 * mm, 55 * mm, 51 * mm], repeatRows=1)
            exercise_table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), dark_green),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, pale_green]),
                ("BOX", (0, 0), (-1, -1), 0.5, line),
                ("INNERGRID", (0, 0), (-1, -1), 0.3, line),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]))
            story.append(exercise_table)

    story.append(Paragraph("Resumen escrito por el alumno", styles["section"]))
    story.append(Paragraph(_pdf_text(week.get("summary"), "Sin resumen semanal registrado."), styles["body"]))
    generated_at = current_site_datetime().strftime("%d/%m/%Y a las %H:%M")
    story.extend([
        Spacer(1, 12),
        HRFlowable(width="100%", thickness=0.6, color=line, spaceAfter=6),
        Paragraph(f"Documento generado desde el portal de Aura el {generated_at}.", styles["small"]),
    ])
    doc.build(story, onFirstPage=draw_footer, onLaterPages=draw_footer)
    return buffer.getvalue()


def load_chat_messages(username: str) -> list[dict]:
    records = load_json(CHATS_PATH, [])
    if not isinstance(records, list):
        return []
    target = username.strip().lower()
    filtered = []
    for item in records:
        if not isinstance(item, dict):
            continue
        if str(item.get("username", "")).strip().lower() != target:
            continue
        try:
            created_at = int(item.get("created_at", 0) or 0)
        except (TypeError, ValueError):
            created_at = 0
        filtered.append(
            {
                "id": str(item.get("id", "")),
                "username": str(item.get("username", "")),
                "author": str(item.get("author", "")),
                "text": str(item.get("text", "")),
                "created_at": created_at,
            }
        )
    filtered.sort(key=lambda entry: entry.get("created_at", 0))
    return filtered


def render_chat_panel(username: str, role: str) -> str:
    messages = load_chat_messages(username)
    items = []
    for msg in messages[-200:]:
        author = msg.get("author", "")
        own = "is-own" if (role == "user" and author == "user") or (role == "admin" and author == "coach") else ""
        author_label = "Alumno" if author == "user" else "Profesor"
        created_at = format_datetime(msg.get("created_at", 0))
        text = html.escape(msg.get("text", ""))
        items.append(
            "\n".join(
                [
                    f'<li class="chat-message {own}">',
                    f'  <span class="chat-author">{author_label}</span>',
                    f"  <p>{text}</p>",
                    f'  <span class="chat-time">{created_at}</span>',
                    "</li>",
                ]
            )
        )
    list_html = "\n".join(items) if items else '<li class="chat-empty">Sin mensajes todavía.</li>'
    if role == "admin":
        return "\n".join(
            [
                '<div class="portal-card glass-card chat-panel">',
                f'  <h3 id="coach_chat_title">Comentarios con {html.escape(username)}</h3>',
                f'  <ul id="coach_chat_list" class="chat-list">{list_html}</ul>',
                '  <form class="admin-form chat-form" action="/admin/chat/send" method="post">',
                f'    <input id="coach_chat_username" type="hidden" name="username" value="{html.escape(username)}">',
                '    <div class="form-field">',
                '      <label for="coach_chat_text">Comentario para el alumno</label>',
                '      <textarea id="coach_chat_text" name="text" rows="3" placeholder="Escribe un mensaje..." required></textarea>',
                "    </div>",
                '    <button class="btn glass primary small" type="submit">Enviar</button>',
                "  </form>",
                "</div>",
            ]
        )
    else:
        form_html = "\n".join(
            [
                '<form class="admin-form chat-form" action="/portal/chat/send" method="post">',
                '  <div class="form-field">',
                '    <label for="user_chat_text">Comentarios con tu profesor</label>',
                '    <textarea id="user_chat_text" name="text" rows="3" placeholder="Escribe tu consulta o comentario..." required></textarea>',
                "  </div>",
                '  <button class="btn glass primary small" type="submit">Enviar</button>',
                "</form>",
            ]
        )
    return "\n".join(
        [
            '<div class="portal-card glass-card chat-panel">',
            "  <h3>Comentarios con tu profesor</h3>",
            f'  <ul class="chat-list">{list_html}</ul>',
            form_html,
            "</div>",
        ]
    )


def render_coach_dashboard(applications: list[dict], storage_status: dict) -> str:
    now = datetime.now()
    this_month = 0
    duplicate_rows = 0
    seen_pairs: set[tuple[str, str]] = set()
    duplicate_signatures: set[tuple[str, str]] = set()
    for app in applications:
        created_at = app.get("created_at", 0)
        try:
            created_dt = datetime.fromtimestamp(int(created_at))
        except (TypeError, ValueError, OSError):
            created_dt = None
        if created_dt and created_dt.year == now.year and created_dt.month == now.month:
            this_month += 1
        username = str(app.get("username", "")).strip().lower()
        email = str(app.get("email", "")).strip().lower()
        signature = (username, email)
        if signature in seen_pairs:
            duplicate_signatures.add(signature)
        seen_pairs.add(signature)
    for app in applications:
        signature = (
            str(app.get("username", "")).strip().lower(),
            str(app.get("email", "")).strip().lower(),
        )
        if signature in duplicate_signatures:
            duplicate_rows += 1

    total = len(applications)
    approved = sum(1 for app in applications if app.get("approved"))
    pending = total - approved
    storage_mode = storage_status.get("mode", "local")
    storage_class = "storage-local"
    if storage_mode == "db_ok":
        storage_class = "storage-ok"
    elif storage_mode in {"db_error", "db_required_missing"}:
        storage_class = "storage-error"
    storage_title = html.escape(str(storage_status.get("title", "")))
    storage_detail = html.escape(str(storage_status.get("detail", "")))
    storage_debug = html.escape(str(storage_status.get("debug", "")))
    storage_strict = bool(storage_status.get("strict"))
    storage_lines = [
        f'  <div class="storage-pill {storage_class}">',
        '    <span class="storage-pill-label">Estado de guardado</span>',
        f"    <strong>{storage_title}</strong>",
        f"    <span>{storage_detail}</span>",
    ]
    if storage_strict:
        storage_lines.append("    <span>Modo estricto activo: no se usa JSON local como respaldo.</span>")
    if storage_mode in {"db_error", "db_required_missing"} and storage_debug:
        storage_lines.extend(
            [
                '    <details class="storage-pill-debug">',
                "      <summary>Ver detalle técnico</summary>",
                f"      <pre>{storage_debug}</pre>",
                "    </details>",
            ]
        )
    storage_lines.append("  </div>")
    storage_html = "\n".join(storage_lines)

    smtp_settings = load_smtp_settings()
    smtp_enabled = bool(smtp_settings.get("enabled"))
    smtp_missing = smtp_missing_fields(smtp_settings)
    smtp_error = SMTP_LAST_ERROR.strip()
    smtp_class = "storage-local"
    smtp_title = "SMTP desactivado"
    smtp_detail = "Define credenciales SMTP (host, usuario y contraseña) en Render para activar correos."
    if smtp_enabled and smtp_missing:
        smtp_class = "storage-error"
        smtp_title = "SMTP incompleto"
        smtp_detail = f"Faltan variables: {', '.join(smtp_missing)}."
    elif smtp_enabled and smtp_error:
        smtp_class = "storage-error"
        smtp_title = "SMTP con error"
        smtp_detail = "Hubo un error de envío. Abre el detalle técnico para ver la causa exacta."
    elif smtp_enabled:
        smtp_class = "storage-ok"
        smtp_title = "SMTP listo"
        smtp_detail = "Configuración cargada. Registro y recuperación deberían enviar correo."

    smtp_host = str(smtp_settings.get("host", "")).strip() or "(vacío)"
    smtp_user = str(smtp_settings.get("username", "")).strip() or "(vacío)"
    smtp_admin = str(smtp_settings.get("admin_email", "")).strip() or "(usa AURA_SMTP_USER)"
    smtp_host_source = str(smtp_settings.get("source_host", "")).strip() or "no detectado"
    smtp_user_source = str(smtp_settings.get("source_username", "")).strip() or "no detectado"
    smtp_pass_source = str(smtp_settings.get("source_password", "")).strip() or "no detectado"
    smtp_port = int(smtp_settings.get("port", 587))
    smtp_tls = bool(smtp_settings.get("use_tls", True))
    smtp_ssl = bool(smtp_settings.get("use_ssl", False))
    smtp_security = "SSL directo" if smtp_ssl else ("STARTTLS" if smtp_tls else "Sin STARTTLS")

    smtp_lines = [
        f'  <div class="storage-pill {smtp_class}">',
        '    <span class="storage-pill-label">Estado SMTP</span>',
        f"    <strong>{html.escape(smtp_title)}</strong>",
        f"    <span>{html.escape(smtp_detail)}</span>",
        (
            "    <span>"
            f"Host: {html.escape(smtp_host)} · Puerto: {smtp_port} · Seguridad: {html.escape(smtp_security)}"
            "</span>"
        ),
        f"    <span>Usuario SMTP: {html.escape(smtp_user)}</span>",
        f"    <span>Bandeja admin: {html.escape(smtp_admin)}</span>",
        (
            "    <span>"
            f"Origen variables: host={html.escape(smtp_host_source)} · "
            f"user={html.escape(smtp_user_source)} · pass={html.escape(smtp_pass_source)}"
            "</span>"
        ),
    ]
    if smtp_error:
        smtp_lines.extend(
            [
                '    <details class="storage-pill-debug">',
                "      <summary>Ver detalle técnico SMTP</summary>",
                f"      <pre>{html.escape(smtp_error)}</pre>",
                "    </details>",
            ]
        )
    smtp_lines.append("  </div>")
    smtp_html = "\n".join(smtp_lines)
    student_options = "".join(
        [
            f'<option value="{html.escape(str(app.get("username", "")))}">{html.escape(str(app.get("username", "")))}</option>'
            for app in applications
            if str(app.get("username", "")).strip()
        ]
    )
    pdf_disabled = "" if student_options else " disabled"
    import_tools_html = "\n".join(
        [
            '      <div class="coach-import-grid">',
            '        <section class="coach-import-card">',
            "          <h4>Importar alumnos desde Harbiz</h4>",
            '          <p class="admin-note">Sube el CSV exportado de Harbiz. Aura creará solo alumnos nuevos y saltará emails ya existentes.</p>',
            '          <form class="admin-form" action="/admin/import/harbiz" method="post" enctype="multipart/form-data">',
            '            <div class="form-field">',
            '              <label for="harbiz_csv">CSV Harbiz</label>',
            '              <input id="harbiz_csv" name="harbiz_csv" type="file" accept=".csv,text/csv" required>',
            "            </div>",
            '            <div class="form-field">',
            '              <label for="harbiz_password">Contraseña temporal</label>',
            '              <input id="harbiz_password" name="default_password" type="text" placeholder="Si lo dejas vacío, Aura generará una por alumno">',
            "            </div>",
            '            <button class="btn glass primary small" type="submit">Importar CSV</button>',
            "          </form>",
            "        </section>",
            '        <section class="coach-import-card">',
            "          <h4>Subir entrenamiento por Excel</h4>",
            '          <p class="admin-note">Sube un .xlsx o .csv con la plantilla de columnas. También acepta PDF antiguo, pero Excel es el formato recomendado.</p>',
            '          <form class="admin-form" action="/admin/plan/import-file" method="post" enctype="multipart/form-data">',
            '            <div class="form-row">',
            '              <div class="form-field">',
            '                <label for="pdf_username">Alumno</label>',
            f'                <select id="pdf_username" name="username"{pdf_disabled}>{student_options}</select>',
            "              </div>",
            '              <div class="form-field">',
            '                <label for="pdf_mode">Modo</label>',
            '                <select id="pdf_mode" name="mode">',
            '                  <option value="append">Añadir como nuevas semanas</option>',
            '                  <option value="replace">Sustituir plan guardando copia interna</option>',
            "                </select>",
            "              </div>",
            "            </div>",
            '            <div class="form-field">',
            '              <label for="training_file">Excel / CSV de entrenamiento</label>',
            '              <input id="training_file" name="training_file" type="file" accept=".xlsx,.csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,text/csv,application/pdf,.pdf" required>',
            "            </div>",
            f'            <button class="btn glass primary small" type="submit"{pdf_disabled}>Importar entrenamiento</button>',
            "          </form>",
            '          <details class="pdf-format-help">',
            "            <summary>Ver columnas exactas para Excel</summary>",
            "            <pre>ALUMNO,PLAN,SEMANA,TITULO_SEMANA,OBJETIVO_SEMANA,DIA,TITULO_DIA,TIPO,BLOQUE,NOMBRE,SERIES,REPS_TIEMPO,CARGA,DESCANSO,RONDAS,DURACION,INTERVALO,DESCANSO_ENTRE,DESCANSO_FINAL,NOTAS\nporras,Bloque fuerza,3,Semana 3,Mejorar resistencia,1,Tirón,EJERCICIO,,Dominadas estrictas,5,5,peso corporal,90s,,,,,,rango completo\nporras,Bloque fuerza,3,Semana 3,Mejorar resistencia,1,Tirón,SUPERSERIE,,Tirón técnico,,,,,3,,,45s,90s,sin perder forma\nporras,Bloque fuerza,3,Semana 3,Mejorar resistencia,1,Tirón,EJERCICIO,Tirón técnico,Remo australiano,3,10-12,peso corporal,30s,,,,,,pecho a la barra\nporras,Bloque fuerza,3,Semana 3,Mejorar resistencia,1,Tirón,EMOM,,Finisher,,,,,,4 min,1 min,,2 min,bajar reps si falla técnica\nporras,Bloque fuerza,3,Semana 3,Mejorar resistencia,1,Tirón,EJERCICIO,Finisher,Dominadas,1,4,peso corporal,resto del minuto,,,,,,minuto impar\nporras,Bloque fuerza,3,Semana 3,Mejorar resistencia,1,Tirón,UNBROKEN,,Resistencia final,,,,,2,,,,2 min,sin romper la serie\nporras,Bloque fuerza,3,Semana 3,Mejorar resistencia,1,Tirón,EJERCICIO,Resistencia final,Flexiones,2,20 unbroken,peso corporal,,,,,,,pecho cerca del suelo</pre>",
            "          </details>",
            "        </section>",
            "      </div>",
        ]
    )
    return "\n".join(
        [
            '<div class="admin-card glass-card admin-wide">',
            '  <details class="admin-collapsible admin-main-collapsible" open>',
            '    <summary class="admin-collapsible-summary admin-main-summary">',
            '      <div class="admin-collapsible-main">',
            "        <strong>Gestión de alumnos</strong>",
            "        <span>Estado de guardado, métricas y filtro</span>",
            "      </div>",
            '      <span class="admin-collapsible-tag">Dashboard</span>',
            "    </summary>",
            '    <div class="admin-collapsible-content coach-dashboard">',
            "      <div class=\"coach-dashboard-head\">",
            '        <a class="btn glass ghost small" href="/admin/export/json">⬇ Descargar todos los JSON en ZIP</a>',
        '        <form class="admin-inline-form" action="/admin/plan/backups/clear" method="post" onsubmit="return confirm(\'¿Borrar las copias internas de planes de todos los alumnos? El plan actual de cada alumno no se toca.\')">',
        '          <button class="btn glass ghost small" type="submit">🗑 Borrar copias internas</button>',
        "        </form>",
            '        <form class="admin-inline-form" action="/admin/smtp/test" method="post">',
            '          <button class="btn glass ghost small" type="submit">Probar SMTP</button>',
            "        </form>",
            "      </div>",
            storage_html,
            smtp_html,
            "      <div class=\"coach-stats\">",
            f"        <span>Total de alumnos: <strong>{total}</strong></span>",
            f"        <span>Activos: <strong>{approved}</strong></span>",
            f"        <span>Pendientes: <strong>{pending}</strong></span>",
            f"        <span>Altas este mes: <strong>{this_month}</strong></span>",
            f"        <span>Posibles duplicados: <strong>{duplicate_rows}</strong></span>",
            "      </div>",
            '      <div class="form-field">',
            '        <label for="student_search">Buscar alumno (usuario, email o ID)</label>',
            '        <input id="student_search" type="text" placeholder="Escribe para filtrar...">',
            "      </div>",
            import_tools_html,
            "    </div>",
            "  </details>",
            "</div>",
        ]
    )


def render_visit_metrics() -> str:
    stats = load_visit_stats()
    daily_views = stats.get("daily_views", {})
    now = current_site_datetime()
    today_key = now.strftime("%Y-%m-%d")
    recent_days = {(now - timedelta(days=offset)).strftime("%Y-%m-%d") for offset in range(7)}
    today_views = int(daily_views.get(today_key, 0))
    recent_views = sum(int(daily_views.get(day_key, 0)) for day_key in recent_days)
    total_views = int(stats.get("total_views", 0))
    unique_visitors = int(stats.get("unique_visitors", 0))
    has_visits = total_views > 0
    status_class = "storage-ok" if has_visits else "storage-local"
    status_title = "Contador activo" if has_visits else "Esperando primeras visitas"
    last_visit_text = html.escape(format_visit_timestamp(stats.get("last_visit_at", 0)))

    return "\n".join(
        [
            '<div class="admin-card glass-card admin-wide">',
            '  <details class="admin-collapsible admin-main-collapsible" open>',
            '    <summary class="admin-collapsible-summary admin-main-summary">',
            '      <div class="admin-collapsible-main">',
            "        <strong>Visitas a la web</strong>",
            "        <span>Actividad de la pagina principal en hora de Madrid</span>",
            "      </div>",
            '      <span class="admin-collapsible-tag">Metricas</span>',
            "    </summary>",
            '    <div class="admin-collapsible-content coach-dashboard">',
            '      <div class="coach-stats">',
            f"        <span>Visitas totales: <strong>{format_admin_number(total_views)}</strong></span>",
            f"        <span>Visitantes unicos: <strong>{format_admin_number(unique_visitors)}</strong></span>",
            f"        <span>Hoy: <strong>{format_admin_number(today_views)}</strong></span>",
            f"        <span>Ultimos 7 dias: <strong>{format_admin_number(recent_views)}</strong></span>",
            "      </div>",
            f'      <div class="storage-pill {status_class}">',
            '        <span class="storage-pill-label">Actividad</span>',
            f"        <strong>{html.escape(status_title)}</strong>",
            "        <span>Cuenta las aperturas de la pagina principal.</span>",
            "        <span>Los visitantes unicos se estiman por navegador usando una cookie persistente.</span>",
            f"        <span>Ultima visita detectada: {last_visit_text} (hora de Madrid).</span>",
            "      </div>",
            "    </div>",
            "  </details>",
            "</div>",
        ]
    )


def plan_day_to_text(day: dict) -> str:
    items = day.get("items") if isinstance(day, dict) else []
    if not isinstance(items, list):
        return ""
    lines = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_type = normalize_training_block_type(item.get("type", ""))
        if item_type in PLAN_BLOCK_TYPES:
            if item_type == "emom":
                parts = [
                    "EMOM",
                    str(item.get("name", "")).strip(),
                    str(item.get("duration", "")).strip(),
                    str(item.get("interval", "")).strip(),
                    str(item.get("rest_after", "")).strip(),
                    str(item.get("notes", "")).strip(),
                ]
            elif item_type == "unbroken":
                parts = [
                    "UNBROKEN",
                    str(item.get("name", "")).strip(),
                    str(item.get("rounds", "")).strip(),
                    str(item.get("rest_between", "")).strip(),
                    str(item.get("rest_after", "")).strip(),
                    str(item.get("notes", "")).strip(),
                ]
            else:
                parts = [
                    "SUPERSERIE",
                    str(item.get("name", "")).strip(),
                    str(item.get("rounds", "")).strip(),
                    str(item.get("rest_between", "")).strip(),
                    str(item.get("rest_after", "")).strip(),
                    str(item.get("notes", "")).strip(),
                ]
            while parts and not parts[-1]:
                parts.pop()
            lines.append(" | ".join(parts))
            for sub_item in item.get("exercises", []):
                if not isinstance(sub_item, dict):
                    continue
                sub_parts = [
                    str(sub_item.get("exercise", "")).strip(),
                    str(sub_item.get("sets", "")).strip(),
                    str(sub_item.get("reps", "")).strip(),
                    str(sub_item.get("weight", "")).strip(),
                    str(sub_item.get("rest", "")).strip(),
                    str(sub_item.get("notes", "")).strip(),
                ]
                while sub_parts and not sub_parts[-1]:
                    sub_parts.pop()
                if sub_parts:
                    lines.append("- " + " | ".join(sub_parts))
            continue
        parts = [
            str(item.get("exercise", "")).strip(),
            str(item.get("sets", "")).strip(),
            str(item.get("reps", "")).strip(),
            str(item.get("weight", "")).strip(),
            str(item.get("rest", "")).strip(),
            str(item.get("notes", "")).strip(),
        ]
        while parts and not parts[-1]:
            parts.pop()
        if parts:
            lines.append(" | ".join(parts))
    return "\n".join(lines)


def plan_week_to_texts(week: dict) -> list[str]:
    days = week.get("days")
    if not isinstance(days, list):
        return ["" for _ in range(7)]
    texts = [plan_day_to_text(day) for day in days]
    if len(texts) < 7:
        texts.extend(["" for _ in range(7 - len(texts))])
    return texts[:7]


def portal_item_status(item: dict) -> tuple[str, str]:
    status = str(item.get("status", "")).strip()
    if status == "done":
        return "Completado", "done"
    if status == "missed":
        return "Fallado", "missed"
    return "Pendiente", "pending"


def portal_item_meta_html(item: dict) -> str:
    meta_parts = []
    fields = [
        ("Series", item.get("sets", "")),
        ("Reps", item.get("reps", "")),
        ("Peso", item.get("weight", "")),
        ("Descanso", item.get("rest", "")),
        ("Notas", item.get("notes", "")),
    ]
    for label, value in fields:
        cleaned = str(value or "").strip()
        if cleaned:
            meta_parts.append(f"<span>{label}: {html.escape(cleaned)}</span>")
    return "".join(meta_parts) if meta_parts else "<span>Trabajo técnico.</span>"


def portal_block_meta_html(item: dict) -> str:
    item_type = normalize_training_block_type(item.get("type", ""))
    fields = []
    if item_type == "emom":
        fields = [
            ("Duración", item.get("duration", "")),
            ("Cada", item.get("interval", "")),
            ("Descanso final", item.get("rest_after", "")),
        ]
    elif item_type == "unbroken":
        fields = [
            ("Rondas", item.get("rounds", "")),
            ("Objetivo", item.get("rest_between", "")),
            ("Descanso final", item.get("rest_after", "")),
        ]
    else:
        fields = [
            ("Rondas", item.get("rounds", "")),
            ("Descanso entre superseries", item.get("rest_between", "")),
            ("Descanso final", item.get("rest_after", "")),
        ]
    if str(item.get("notes", "")).strip():
        fields.append(("Notas", item.get("notes", "")))
    parts = [
        f"<span>{label}: {html.escape(str(value).strip())}</span>"
        for label, value in fields
        if str(value or "").strip()
    ]
    return "".join(parts)


def render_portal_exercise_item(item: dict, week_index: int, day_index: int, item_index: int, sub_index: int | None = None) -> str:
    exercise = html.escape(str(item.get("exercise", "")).strip() or "Ejercicio")
    status_badge, status_class = portal_item_status(item)
    status_note = html.escape(str(item.get("status_note", "")).strip())
    student_note = html.escape(str(item.get("student_note", "")).strip())
    sub_input = ""
    if sub_index is not None:
        sub_input = f'                <input type="hidden" name="sub_item" value="{sub_index}">'
    return "\n".join(
        [
            f'            <div class="plan-item portal-item {status_class}">',
            '              <div class="portal-item-head">',
            f"                <h4>{exercise}</h4>",
            f'                <span class="item-status {status_class}">{status_badge}</span>',
            "              </div>",
            f'              <div class="plan-meta">{portal_item_meta_html(item)}</div>',
            f'              <p class="item-status-note"{"" if status_note else " hidden"}>{status_note}</p>',
            '              <form class="item-status-form" action="/portal/item/update" method="post" data-portal-item-form>',
            f'                <input type="hidden" name="week" value="{week_index}">',
            f'                <input type="hidden" name="day" value="{day_index}">',
            f'                <input type="hidden" name="item" value="{item_index}">',
            sub_input,
            '                <div class="status-buttons">',
            f'                  <button class="status-button done{" is-active" if status_class == "done" else ""}" type="submit" name="status" value="done">Hecho</button>',
            f'                  <button class="status-button missed{" is-active" if status_class == "missed" else ""}" type="submit" name="status" value="missed">Fallé</button>',
            "                </div>",
            f'                <input class="status-note" name="status_note" type="text" placeholder="Motivo (opcional)" value="{status_note}">',
            f'                <textarea class="day-feedback" name="student_note" rows="2" placeholder="Pesos usados / sensaciones">{student_note}</textarea>',
            '                <small class="portal-save-state" aria-live="polite"></small>',
            '                <button class="btn glass ghost small" type="submit">Guardar</button>',
            "              </form>",
            "            </div>",
        ]
    )


def render_portal_plan_item(item: dict, week_index: int, day_index: int, item_index: int) -> str:
    item_type = normalize_training_block_type(item.get("type", ""))
    if item_type in PLAN_BLOCK_TYPES:
        label = "EMOM" if item_type == "emom" else ("Set unbroken" if item_type == "unbroken" else "Superserie")
        name = html.escape(str(item.get("name", "")).strip() or label)
        block_meta = portal_block_meta_html(item)
        exercises = item.get("exercises")
        if not isinstance(exercises, list):
            exercises = []
        cards = []
        for sub_index, sub_item in enumerate(exercises, start=1):
            if not isinstance(sub_item, dict):
                continue
            # Each exercise is a horizontal card, retaining its original block/sub index.
            cards.append("\n".join([
                f'<section class="portal-block portal-block-{item_type}">',
                '  <div class="portal-block-head">',
                f'    <span class="portal-block-badge">{label}</span>',
                f'    <h4>{name}</h4>',
                '  </div>',
                f'  <p class="block-exercise-position">Ejercicio {sub_index} de {len(exercises)} del bloque</p>',
                f'  <div class="plan-meta portal-block-meta">{block_meta}</div>' if block_meta else "",
                '  <div class="portal-block-items">',
                render_portal_exercise_item(sub_item, week_index, day_index, item_index, sub_index),
                '  </div>',
                '</section>',
            ]))
        if not cards:
            return f'<section class="portal-block"><h4>{name}</h4><p class="plan-empty">Bloque sin ejercicios.</p></section>'
        return "\n".join(cards)
    return render_portal_exercise_item(item, week_index, day_index, item_index)


def render_training_plan(plan: dict, active_week: int | None = None) -> str:
    normalized = normalize_plan(plan)
    all_weeks = normalized.get("weeks", [])
    if not isinstance(all_weeks, list):
        all_weeks = []
    visible_weeks = [
        (index, week)
        for index, week in enumerate(all_weeks, start=1)
        if isinstance(week, dict) and plan_week_has_content(week)
    ]
    week_count = len(all_weeks)
    if active_week is None or active_week < 1 or active_week > week_count:
        active_week = None
    week_options = "\n".join(
        [f'      <option value="{index}">Semana {index}</option>' for index, _week in visible_weeks]
    )
    parts = [
        '<div class="training-board glass-card" data-stagger>',
        f'  <div class="training-head"><h3>{html.escape(normalized.get("title") or "Plan de entrenamiento")}</h3></div>',
    ]
    if not visible_weeks:
        parts.extend(
            [
                '  <p class="plan-empty">Todavía no hay entrenamientos cargados.</p>',
                "</div>",
                '<input type="hidden" id="portal_week_current" value="all">',
            ]
        )
        return "\n".join(parts)
    parts.extend(
        [
            '  <div class="training-filter">',
            '    <label for="portal_week_select">Semana</label>',
            '    <select id="portal_week_select">',
            '      <option value="all">Todas</option>',
            week_options,
            "    </select>",
            "  </div>",
            '  <div class="training-grid">',
        ]
    )
    for week_index, week in visible_weeks:
        week_title = html.escape(week.get("title") or f"Semana {week_index}")
        week_summary = html.escape(week.get("summary", ""))
        week_stats = compute_week_progress(week)
        hidden_class = ""
        if active_week and active_week != week_index:
            hidden_class = " is-hidden-week"
        donut_done = week_stats["done_pct"]
        donut_missed = week_stats["missed_pct"]
        donut_pending = max(0, 100 - donut_done - donut_missed)
        donut_style = (
            "style=\"--done:"
            f"{donut_done};--missed:{donut_missed};--pending:{donut_pending};\""
        )
        open_attr = ""
        if active_week is None or active_week == week_index:
            open_attr = " open"
        parts.append(
            f'    <details class="training-week stagger-item{hidden_class}" id="week{week_index}" data-week="{week_index}"{open_attr}>'
        )
        parts.append('      <summary class="training-week-summary">')
        parts.append('        <div class="training-week-top">')
        parts.append(f'          <div class="training-week-title">{week_title}</div>')
        parts.append(
            f'          <div class="week-kpi"><span>Hechos {week_stats["done"]} ({week_stats["done_pct"]}%)</span><span>Fallos {week_stats["missed"]} ({week_stats["missed_pct"]}%)</span><span>Pendientes {week_stats["pending"]} ({week_stats["pending_pct"]}%)</span></div>'
        )
        parts.append("        </div>")
        parts.append(
            '        <span class="training-week-toggle" data-open-label="Minimizar" data-closed-label="Maximizar" aria-hidden="true">Minimizar</span>'
        )
        parts.append("      </summary>")
        parts.append('      <div class="training-week-body">')
        parts.append('      <div class="week-chart-row">')
        parts.append(
            f'        <div class="week-donut" {donut_style}><span>{week_stats["done_pct"]}%</span></div>'
        )
        parts.append(
            f'        <div class="week-bar"><span style="--done:{donut_done};--missed:{donut_missed};--pending:{donut_pending};"></span></div>'
        )
        parts.append("      </div>")
        parts.append('      <div class="day-grid">')
        days = week.get("days") or []
        rendered_days = 0
        for day_index, day_text in enumerate(days, start=1):
            if isinstance(day_text, dict) and not plan_day_has_content(day_text):
                continue
            day_title = html.escape(day_text.get("title", "")) if isinstance(day_text, dict) else ""
            rest_flag = bool(day_text.get("rest")) if isinstance(day_text, dict) else False
            day_label = day_title or DAY_LABELS[(day_index - 1) % len(DAY_LABELS)]
            day_stats = compute_day_progress(day_text if isinstance(day_text, dict) else {})
            rendered_days += 1
            parts.append('        <div class="day-card">')
            parts.append('          <div class="day-card-head">')
            parts.append(f'            <span class="day-label">Día {day_index}</span>')
            parts.append(f'            <strong class="day-title">{html.escape(day_label)}</strong>')
            parts.append(
                f'            <span class="day-mini-stats">Hechos {day_stats["done"]} · Fallos {day_stats["missed"]} · Pendientes {day_stats["pending"]}</span>'
            )
            parts.append("          </div>")
            items = day_text.get("items") if isinstance(day_text, dict) else []
            if rest_flag or not isinstance(items, list) or not items:
                parts.append('          <p class="plan-empty">Descanso o movilidad.</p>')
            if not rest_flag and isinstance(items, list) and items:
                track_id = f"day-exercises-{week_index}-{day_index}"
                parts.append(f'<div class="day-exercise-navigation" data-day-navigation="{track_id}">')
                parts.append(f'<p id="{track_id}-hint">↔ Desliza para ver los ejercicios de este día</p>')
                parts.append('</div>')
                parts.append(f'<div id="{track_id}" class="plan-items portal-items-row" data-day-exercises role="region" aria-label="Ejercicios del día {day_index}, semana {week_index}" aria-describedby="{track_id}-hint" tabindex="0">')
                for item_index, item in enumerate(items, start=1):
                    if not isinstance(item, dict):
                        continue
                    parts.append(render_portal_plan_item(item, week_index, day_index, item_index))
                parts.append("          </div>")
            parts.append('        </div>')
        if rendered_days == 0:
            parts.append('        <p class="plan-empty">Semana sin entrenamientos cargados todavía.</p>')
        parts.append("      </div>")
        parts.append('      <form class="week-summary" action="/portal/week/update" method="post" data-portal-week-form>')
        parts.append(f'        <input type="hidden" name="week" value="{week_index}">')
        parts.append('        <label>Resumen semanal</label>')
        parts.append(
            f'        <textarea name="summary" rows="3" placeholder="Resumen de la semana">{week_summary}</textarea>'
        )
        parts.append('        <small class="portal-save-state" aria-live="polite"></small>')
        parts.append('        <button class="btn glass ghost small" type="submit">Guardar resumen</button>')
        parts.append("      </form>")
        whatsapp_text = urllib.parse.quote(
            f"Te paso mi informe de entrenamiento de la semana {week_index} de Aura Calistenia. PDF: "
        )
        pdf_href = f"/portal/week/comments.pdf?week={week_index}"
        parts.append('      <div class="week-report-card">')
        parts.append('        <div class="week-report-copy"><strong>Tu informe semanal</strong><span>Reúne ejercicios, hechos, fallos, pendientes, cargas, sensaciones y comentarios.</span></div>')
        parts.append('        <div class="week-export-actions">')
        parts.append(f'          <a class="btn glass primary small" href="{pdf_href}" target="_blank" rel="noopener">Generar PDF semanal</a>')
        parts.append(f'          <a class="btn glass ghost small" href="https://wa.me/?text={whatsapp_text}" target="_blank" rel="noopener">Compartir por WhatsApp</a>')
        parts.append("        </div>")
        parts.append("      </div>")
        parts.append("      </div>")
        parts.append("    </details>")
    parts.append("  </div>")
    parts.append("</div>")
    parts.append(
        f'<input type="hidden" id="portal_week_current" value="{active_week if active_week else "all"}">'
    )
    return "\n".join(parts)


def render_submission_media(submission: dict) -> str:
    file_name = submission.get("file") or ""
    video_url = submission.get("video_url") or ""
    if file_name:
        ext = Path(file_name).suffix.lower()
        src = f"/uploads/{file_name}"
        if ext in ALLOWED_IMAGE_EXT:
            return (
                f'<img src="{html.escape(src)}" alt="{html.escape(submission.get("title", ""))}" '
                'loading="lazy" decoding="async">'
            )
        return (
            f'<video data-src="{html.escape(src)}" muted playsinline preload="none"></video>'
        )
    if video_url:
        return (
            f'<a class="btn glass ghost small" href="{html.escape(video_url)}" '
            f'target="_blank" rel="noopener">Ver vídeo</a>'
        )
    return PLACEHOLDER_SVG


def render_submission_comments(comments: list[dict]) -> str:
    if not comments:
        return '<p class="form-note">Sin comentarios todavía.</p>'
    items = []
    for comment in comments:
        text = html.escape(comment.get("text", ""))
        created = format_date(comment.get("created_at", 0))
        items.append(f'<li><span>{created}</span><p>{text}</p></li>')
    return f'<ul class="comment-list">{"".join(items)}</ul>'


def render_user_submissions(submissions: list[dict], username: str) -> str:
    cards = []
    for sub in submissions:
        if sub.get("username") != username:
            continue
        title = html.escape(sub.get("title", "Envío"))
        desc = html.escape(sub.get("description", ""))
        created = format_date(sub.get("created_at", 0))
        media = render_submission_media(sub)
        comments_html = render_submission_comments(sub.get("comments", []))
        cards.append(
            "\n".join(
                [
                    '<div class="submission-card glass-card stagger-item">',
                    f"  <div class=\"submission-head\"><h4>{title}</h4><span>{created}</span></div>",
                    f"  <p>{desc}</p>",
                    f"  <div class=\"submission-media\">{media}</div>",
                    f"  <div class=\"submission-comments\">{comments_html}</div>",
                    "</div>",
                ]
            )
        )
    return "\n".join(cards) if cards else "<p class=\"form-note\">Aún no tienes envíos.</p>"


def render_admin_submissions(submissions: list[dict]) -> str:
    cards = []
    for sub in submissions:
        raw_id = sub.get("id", "")
        sub_id = html.escape(raw_id)
        comment_id = html.escape(f"comment_{raw_id}")
        username = html.escape(sub.get("username", ""))
        title = html.escape(sub.get("title", "Envío"))
        desc = html.escape(sub.get("description", ""))
        created = format_date(sub.get("created_at", 0))
        media = render_submission_media(sub)
        comments_html = render_submission_comments(sub.get("comments", []))
        cards.append(
            "\n".join(
                [
                    '<div class="submission-card glass-card stagger-item">',
                    f"  <div class=\"submission-head\"><h4>{title}</h4><span>{created}</span></div>",
                    f"  <p class=\"submission-user\">Alumno: {username}</p>",
                    f"  <p>{desc}</p>",
                    f"  <div class=\"submission-media\">{media}</div>",
                    f"  <div class=\"submission-comments\">{comments_html}</div>",
                    "  <form class=\"admin-form\" action=\"/admin/submissions/comment\" method=\"post\">",
                    f"    <input type=\"hidden\" name=\"id\" value=\"{sub_id}\">",
                    "    <div class=\"form-field\">",
                    f"      <label for=\"{comment_id}\">Comentario técnico</label>",
                    f"      <textarea id=\"{comment_id}\" name=\"comment\" rows=\"3\" required></textarea>",
                    "    </div>",
                    "    <button class=\"btn glass primary small\" type=\"submit\">Enviar comentario</button>",
                    "  </form>",
                    "  <form class=\"admin-form\" action=\"/admin/submissions/delete\" method=\"post\">",
                    f"    <input type=\"hidden\" name=\"id\" value=\"{sub_id}\">",
                    "    <button class=\"btn glass ghost small\" type=\"submit\">Eliminar envío</button>",
                    "  </form>",
                    "</div>",
                ]
            )
        )
    return "\n".join(cards) if cards else "<p class=\"form-note\">Sin envíos todavía.</p>"


def render_forgot_password_block(prefix: str) -> str:
    safe_prefix = re.sub(r"[^a-z0-9_-]", "", prefix.lower()) or "reset"
    user_id = f"{safe_prefix}_reset_user"
    email_id = f"{safe_prefix}_reset_email"
    return "\n".join(
        [
            '<details class="forgot-password-block">',
            "  <summary>¿Olvidaste tu contraseña?</summary>",
            '  <form class="admin-form" action="/password/forgot" method="post">',
            '    <div class="form-row">',
            '      <div class="form-field">',
            f'        <label for="{user_id}">Usuario</label>',
            f'        <input id="{user_id}" name="username" type="text" required>',
            "      </div>",
            '      <div class="form-field">',
            f'        <label for="{email_id}">Email</label>',
            f'        <input id="{email_id}" name="email" type="email" required>',
            "      </div>",
            "    </div>",
            '    <button class="btn glass primary small" type="submit">Enviar enlace</button>',
            '    <p class="form-note">Usa el mismo usuario y correo con el que te registraste.</p>',
            "  </form>",
            "</details>",
        ]
    )


def render_password_reset_page(query: dict[str, list[str]]) -> str:
    token = (query.get("token") or [""])[0].strip()
    access_status = (query.get("access") or [""])[0]
    reset_data = peek_password_reset_token(token) if token else None

    if not access_status and token and not reset_data:
        access_status = "user_reset_invalid"
    alert = build_access_alert(access_status, "user")

    if reset_data:
        username = html.escape(str(reset_data.get("username", "")))
        card = "\n".join(
            [
                '<div class="admin-login glass-card">',
                "  <h2>Restablecer contraseña</h2>",
                f"  {alert}" if alert else "",
                f"  <p>Vas a actualizar la contraseña de <strong>{username}</strong>.</p>",
                '  <form class="admin-form" action="/password/reset" method="post">',
                f'    <input type="hidden" name="token" value="{html.escape(token)}">',
                '    <div class="form-field">',
                '      <label for="reset_password">Nueva contraseña</label>',
                '      <input id="reset_password" name="password" type="password" required>',
                "    </div>",
                '    <div class="form-field">',
                '      <label for="reset_password_confirm">Repite la contraseña</label>',
                '      <input id="reset_password_confirm" name="password_confirm" type="password" required>',
                "    </div>",
                '    <button class="btn glass primary" type="submit">Guardar contraseña</button>',
                "  </form>",
                '  <a class="btn glass ghost small" href="/portal">Volver al acceso</a>',
                "</div>",
            ]
        )
    else:
        fallback_alert = alert or build_access_alert("user_reset_invalid", "user")
        card = "\n".join(
            [
                '<div class="admin-login glass-card">',
                "  <h2>Restablecer contraseña</h2>",
                f"  {fallback_alert}" if fallback_alert else "",
                "  <p>Solicita un nuevo enlace desde el acceso a tu Área Privada.</p>",
                '  <a class="btn glass primary" href="/portal">Ir al portal</a>',
                "</div>",
            ]
        )

    return "\n".join(
        [
            "<!doctype html>",
            "<html lang=\"es\">",
            "  <head>",
            "    <meta charset=\"utf-8\">",
            "    <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">",
            "    <title>Restablecer contraseña - AuraCalistenia</title>",
            "    <link rel=\"preconnect\" href=\"https://fonts.googleapis.com\">",
            "    <link rel=\"preconnect\" href=\"https://fonts.gstatic.com\" crossorigin>",
            "    <link href=\"https://fonts.googleapis.com/css2?family=Bebas+Neue&family=Space+Grotesk:wght@300;400;500;600;700&display=swap\" rel=\"stylesheet\">",
            "    <link rel=\"stylesheet\" href=\"/styles.css?v=20260910-week-report\">",
            "  </head>",
            "  <body class=\"admin-body\">",
            "    <div class=\"noise\" aria-hidden=\"true\"></div>",
            "    <header class=\"nav\">",
            "      <div class=\"nav-inner\">",
            "        <nav class=\"nav-group nav-left\"></nav>",
            "        <a class=\"nav-brand\" href=\"/\" aria-label=\"AuraCalistenia\">",
            "          <span class=\"brand-mark\" aria-hidden=\"true\"></span>",
            "        </a>",
            "        <nav class=\"nav-group nav-right\">",
            "          <a href=\"/\">Inicio</a>",
            "          <a href=\"/portal\">Portal</a>",
            "        </nav>",
            "        <nav class=\"nav-group nav-compact\" aria-label=\"Navegación\">",
            "          <a href=\"/\">Inicio</a>",
            "          <a href=\"/portal\">Portal</a>",
            "        </nav>",
            "      </div>",
            "    </header>",
            "    <main class=\"section\">",
            f"      {card}",
            "    </main>",
            "    <script src=\"/script.js?v=20260927-admin-week-report-2\"></script>",
            "  </body>",
            "</html>",
        ]
    )


def render_review_page(card_html: str, page_title: str = "Revisar solicitud - AuraCalistenia") -> str:
    return "\n".join(
        [
            "<!doctype html>",
            "<html lang=\"es\">",
            "  <head>",
            "    <meta charset=\"utf-8\">",
            "    <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">",
            f"    <title>{html.escape(page_title)}</title>",
            "    <link rel=\"preconnect\" href=\"https://fonts.googleapis.com\">",
            "    <link rel=\"preconnect\" href=\"https://fonts.gstatic.com\" crossorigin>",
            "    <link href=\"https://fonts.googleapis.com/css2?family=Bebas+Neue&family=Space+Grotesk:wght@300;400;500;600;700&display=swap\" rel=\"stylesheet\">",
            "    <link rel=\"stylesheet\" href=\"/styles.css?v=20260910-week-report\">",
            "  </head>",
            "  <body class=\"admin-body\">",
            "    <div class=\"noise\" aria-hidden=\"true\"></div>",
            "    <header class=\"nav\">",
            "      <div class=\"nav-inner\">",
            "        <nav class=\"nav-group nav-left\"></nav>",
            "        <a class=\"nav-brand\" href=\"/\" aria-label=\"AuraCalistenia\">",
            "          <span class=\"brand-mark\" aria-hidden=\"true\"></span>",
            "        </a>",
            "        <nav class=\"nav-group nav-right\">",
            "          <a href=\"/\">Inicio</a>",
            "          <a href=\"/admin\">Admin</a>",
            "        </nav>",
            "        <nav class=\"nav-group nav-compact\" aria-label=\"Navegación\">",
            "          <a href=\"/\">Inicio</a>",
            "          <a href=\"/admin\">Admin</a>",
            "        </nav>",
            "      </div>",
            "    </header>",
            "    <main class=\"section\">",
            f"      {card_html}",
            "    </main>",
            "    <script src=\"/script.js?v=20260927-admin-week-report-2\"></script>",
            "  </body>",
            "</html>",
        ]
    )


def render_access_section(query: dict[str, list[str]], cookie_header: str | None) -> str:
    access_status = (query.get("access") or [""])[0]
    user_alert = build_access_alert(access_status, "user")
    admin_alert = build_access_alert(access_status, "admin")
    admin_user = get_session_user(cookie_header, ADMIN_SESSION_COOKIE, "admin")
    portal_user = get_session_user(cookie_header, USER_SESSION_COOKIE, "user")

    if admin_user:
        return "\n".join(
            [
                '<div class="access-grid" data-stagger>',
                '  <div class="portal-card glass-card stagger-item">',
                "    <h3>Panel admin activo</h3>",
                f"    {admin_alert}" if admin_alert else "",
                "    <p>Puedes editar la web, eventos y alumnos desde el panel.</p>",
                '    <div class="portal-actions">',
                '      <a class="btn glass primary" href="/admin">Ir al panel admin</a>',
                '      <form class="portal-actions" action="/admin/logout" method="post">',
                '        <button class="btn nav-logout-btn" type="submit">Cerrar sesión</button>',
                "      </form>",
                "    </div>",
                "  </div>",
                "</div>",
            ]
        )

    if portal_user:
        return "\n".join(
            [
                '<div class="access-grid" data-stagger>',
                '  <div class="portal-card glass-card stagger-item">',
                "    <h3>Panel de alumno activo</h3>",
                f"    {user_alert}" if user_alert else "",
                f"    <p>Bienvenido, {html.escape(portal_user)}.</p>",
                '    <div class="portal-actions">',
                '      <a class="btn glass primary" href="/portal">Ver mi plan</a>',
                '      <form class="portal-actions" action="/logout" method="post">',
                '        <button class="btn nav-logout-btn" type="submit">Cerrar sesión</button>',
                "      </form>",
                "    </div>",
                "  </div>",
                "</div>",
            ]
        )

    alert = user_alert or admin_alert
    forgot_block = render_forgot_password_block("home")
    login_card = "\n".join(
        [
            '<div class="portal-card glass-card stagger-item">',
            "  <h3>Acceso a tu Área Privada</h3>",
            "  <p>Usa tus credenciales de alumno o admin.</p>",
            f"  {alert}" if alert else "",
            "  <form class=\"admin-form\" action=\"/login\" method=\"post\">",
            "    <div class=\"form-field\">",
            "      <label for=\"portal_user\">Usuario</label>",
            "      <input id=\"portal_user\" name=\"username\" type=\"text\" required>",
            "    </div>",
            "    <div class=\"form-field\">",
            "      <label for=\"portal_pass\">Contraseña</label>",
            "      <input id=\"portal_pass\" name=\"password\" type=\"password\" required>",
            "    </div>",
            "    <button class=\"btn glass primary\" type=\"submit\">Entrar</button>",
            "  </form>",
            forgot_block,
            "</div>",
        ]
    )
    return f'<div class="access-grid" data-stagger>{login_card}</div>'


def render_events(events: list[dict]) -> str:
    parts = []
    for event in events:
        date_text = f"{event.get('date', '')} - {event.get('location', '')}".strip(" -")
        parts.append(
            "\n".join(
                [
                    '<article class="news-card glass-card stagger-item">',
                    f"  <span class=\"news-date\">{html.escape(date_text)}</span>",
                    f"  <h3>{html.escape(event.get('title', ''))}</h3>",
                    f"  <p>{html.escape(event.get('description', ''))}</p>",
                    f"  <span class=\"news-tag\">{html.escape(event.get('tag', ''))}</span>",
                    "</article>",
                ]
            )
        )
    return "\n".join(parts)


def render_video_media(video: dict) -> str:
    file_name = video.get("file") or ""
    video_url = video.get("video_url") or ""
    if file_name:
        ext = Path(file_name).suffix.lower()
        src = f"/uploads/{file_name}"
        if ext in ALLOWED_IMAGE_EXT:
            return (
                f'<img src="{html.escape(src)}" alt="{html.escape(video.get("title", ""))}" '
                'loading="lazy" decoding="async">'
            )
        return (
            f'<video data-src="{html.escape(src)}" muted playsinline preload="none"></video>'
        )
    if video_url:
        ext = Path(video_url).suffix.lower()
        src = html.escape(resolve_public_media_url(video_url))
        if ext in ALLOWED_IMAGE_EXT:
            return (
                f'<img src="{src}" alt="{html.escape(video.get("title", ""))}" '
                'loading="lazy" decoding="async">'
            )
        if ext in ALLOWED_VIDEO_EXT:
            poster = ""
            # Only use bundled posters for their exact local source, not uploaded clips.
            local_path = Path(video_url)
            if local_path.parent.as_posix() == "FOTOS":
                poster_path = Path("assets") / (local_path.stem + "-poster.webp")
                if (BASE_DIR / poster_path).is_file():
                    poster = f' poster="/{html.escape(poster_path.as_posix())}"'
            return f'<video data-src="{src}"{poster} muted playsinline preload="none"></video>'
    return PLACEHOLDER_SVG


def render_video_cards(videos: list[dict]) -> str:
    parts = []
    for video in videos:
        layout = video.get("layout", "")
        layout_class = ""
        if layout in {"tall", "wide"}:
            layout_class = f" {layout}"
        media_html = render_video_media(video)
        video_url = video.get("video_url") or ""
        public_video_url = resolve_public_media_url(video_url)
        link_html = ""
        if public_video_url:
            link_html = (
                f'<a class="video-link glass-pill" href="{html.escape(public_video_url)}" '
                f'target="_blank" rel="noopener">Ver clip</a>'
            )
        parts.append(
            "\n".join(
                [
                    f'<div class="video-card{layout_class} stagger-item">',
                    '  <div class="video-thumb">',
                    f"    {media_html}",
                    f"    {link_html}",
                    "  </div>",
                    "  <div class=\"video-meta\">",
                    f"    <span class=\"tag glass-pill\">{html.escape(video.get('tag', ''))}</span>",
                    f"    <h3>{html.escape(video.get('title', ''))}</h3>",
                    f"    <p>{html.escape(video.get('description', ''))}</p>",
                    "  </div>",
                    "</div>",
                ]
            )
        )
    return "\n".join(parts)


def render_event_list(events: list[dict]) -> str:
    items = []
    total = len(events)
    for index, event in enumerate(events):
        event_id = str(event.get("id", ""))
        raw_title = str(event.get("title", "")).strip()
        raw_date = str(event.get("date", "")).strip()
        raw_location = str(event.get("location", "")).strip()
        raw_description = str(event.get("description", "")).strip()
        raw_tag = str(event.get("tag", "")).strip()
        title = html.escape(raw_title)
        date = html.escape(raw_date)
        location = html.escape(raw_location)
        description = html.escape(raw_description)
        tag = html.escape(raw_tag)
        summary_parts = [part for part in [raw_date, raw_location] if part]
        summary = html.escape(" · ".join(summary_parts)) if summary_parts else "Sin fecha ni lugar"
        title_display = title or "Competición sin título"
        tag_display = tag or "Sin etiqueta"
        open_attr = " open" if index == 0 else ""
        move_up_disabled = " disabled" if index == 0 else ""
        move_down_disabled = " disabled" if index == total - 1 else ""
        items.append(
            "\n".join(
                [
                    '<li class="admin-item admin-edit-item admin-collapsible-item">',
                    f'  <details class="admin-collapsible"{open_attr}>',
                    '    <summary class="admin-collapsible-summary">',
                    '      <div class="admin-collapsible-main">',
                    f"        <strong>{title_display}</strong>",
                    f"        <span>{summary}</span>",
                    "      </div>",
                    f"      <span class=\"admin-collapsible-tag\">{tag_display}</span>",
                    "    </summary>",
                    '    <div class="admin-collapsible-content">',
                    "      <form class=\"admin-form admin-inline-edit\" action=\"/admin/events/update\" method=\"post\">",
                    f"        <input type=\"hidden\" name=\"id\" value=\"{html.escape(event_id)}\">",
                    "        <div class=\"form-row\">",
                    "          <div class=\"form-field\">",
                    "            <label>Título</label>",
                    f"            <input name=\"title\" type=\"text\" value=\"{title}\" required>",
                    "          </div>",
                    "          <div class=\"form-field\">",
                    "            <label>Etiqueta</label>",
                    f"            <input name=\"tag\" type=\"text\" value=\"{tag}\" required>",
                    "          </div>",
                    "        </div>",
                    "        <div class=\"form-row\">",
                    "          <div class=\"form-field\">",
                    "            <label>Fecha</label>",
                    f"            <input name=\"date\" type=\"text\" value=\"{date}\" required>",
                    "          </div>",
                    "          <div class=\"form-field\">",
                    "            <label>Lugar</label>",
                    f"            <input name=\"location\" type=\"text\" value=\"{location}\" required>",
                    "          </div>",
                    "        </div>",
                    "        <div class=\"form-field\">",
                    "          <label>Descripción</label>",
                    f"          <input name=\"description\" type=\"text\" value=\"{description}\" required>",
                    "        </div>",
                    "        <div class=\"admin-actions\">",
                    "          <button class=\"btn glass primary small\" type=\"submit\">Guardar</button>",
                    "        </div>",
                    "      </form>",
                    "      <div class=\"admin-actions\">",
                    "        <form class=\"admin-inline-form\" action=\"/admin/events/move\" method=\"post\">",
                    f"          <input type=\"hidden\" name=\"id\" value=\"{html.escape(event_id)}\">",
                    "          <input type=\"hidden\" name=\"direction\" value=\"up\">",
                    f"          <button class=\"btn glass ghost small\" type=\"submit\"{move_up_disabled}>Subir</button>",
                    "        </form>",
                    "        <form class=\"admin-inline-form\" action=\"/admin/events/move\" method=\"post\">",
                    f"          <input type=\"hidden\" name=\"id\" value=\"{html.escape(event_id)}\">",
                    "          <input type=\"hidden\" name=\"direction\" value=\"down\">",
                    f"          <button class=\"btn glass ghost small\" type=\"submit\"{move_down_disabled}>Bajar</button>",
                    "        </form>",
                    "        <form class=\"admin-inline-form\" action=\"/admin/events/delete\" method=\"post\">",
                    f"          <input type=\"hidden\" name=\"id\" value=\"{html.escape(event_id)}\">",
                    "          <button class=\"btn glass ghost small\" type=\"submit\">Eliminar</button>",
                    "        </form>",
                    "      </div>",
                    "    </div>",
                    "  </details>",
                    "</li>",
                ]
            )
        )
    return "\n".join(items) if items else "<li class=\"admin-item\">Sin competiciones.</li>"


def render_video_list(videos: list[dict]) -> str:
    items = []
    total = len(videos)
    for index, video in enumerate(videos):
        video_id = str(video.get("id", ""))
        raw_title = str(video.get("title", "")).strip()
        raw_tag = str(video.get("tag", "")).strip()
        raw_description = str(video.get("description", "")).strip()
        raw_layout = str(video.get("layout", "")).strip()
        raw_video_url = str(video.get("video_url", "")).strip()
        raw_file = str(video.get("file", "")).strip()
        title = html.escape(raw_title)
        tag = html.escape(raw_tag)
        description = html.escape(raw_description)
        layout = html.escape(raw_layout or "normal")
        video_url = html.escape(raw_video_url)
        file_label = html.escape(raw_file or "-")
        title_display = title or "Vídeo sin título"
        tag_display = tag or "Sin etiqueta"
        layout_label = {"tall": "Tall", "wide": "Wide"}.get(raw_layout, "Normal")
        source_label = "Archivo subido" if raw_file else ("URL externa" if raw_video_url else "Sin fuente")
        meta_summary = html.escape(f"{raw_tag or 'Sin etiqueta'} · {layout_label} · {source_label}")
        search_blob = html.escape(
            " ".join([raw_title, raw_tag, raw_description, raw_video_url, raw_file]).lower()
        )
        open_attr = " open" if index == 0 else ""
        move_up_disabled = " disabled" if index == 0 else ""
        move_down_disabled = " disabled" if index == total - 1 else ""
        layout_options = "".join(
            [
                f'<option value=""{" selected" if raw_layout == "" else ""}>Normal</option>',
                f'<option value="tall"{" selected" if raw_layout == "tall" else ""}>Tall</option>',
                f'<option value="wide"{" selected" if raw_layout == "wide" else ""}>Wide</option>',
            ]
        )
        items.append(
            "\n".join(
                [
                    f'<li class="admin-item admin-edit-item admin-collapsible-item admin-media-item" data-search="{search_blob}">',
                    f'  <details class="admin-collapsible"{open_attr}>',
                    '    <summary class="admin-collapsible-summary">',
                    '      <div class="admin-collapsible-main">',
                    f"        <strong>{title_display}</strong>",
                    f"        <span>{meta_summary}</span>",
                    "      </div>",
                    f"      <span class=\"admin-collapsible-tag\">{layout}</span>",
                    "    </summary>",
                    '    <div class="admin-collapsible-content">',
                    "      <form class=\"admin-form admin-inline-edit\" action=\"/admin/videos/update\" method=\"post\" enctype=\"multipart/form-data\">",
                    f"        <input type=\"hidden\" name=\"id\" value=\"{html.escape(video_id)}\">",
                    "        <div class=\"form-row\">",
                    "          <div class=\"form-field\">",
                    "            <label>Título</label>",
                    f"            <input name=\"title\" type=\"text\" value=\"{title}\" required>",
                    "          </div>",
                    "          <div class=\"form-field\">",
                    "            <label>Etiqueta</label>",
                    f"            <input name=\"tag\" type=\"text\" value=\"{tag}\" required>",
                    "          </div>",
                    "        </div>",
                    "        <div class=\"form-row\">",
                    "          <div class=\"form-field\">",
                    "            <label>Descripción</label>",
                    f"            <input name=\"description\" type=\"text\" value=\"{description}\" required>",
                    "          </div>",
                    "          <div class=\"form-field\">",
                    "            <label>Diseño</label>",
                    f"            <select name=\"layout\">{layout_options}</select>",
                    "          </div>",
                    "        </div>",
                    "        <div class=\"form-row\">",
                    "          <div class=\"form-field\">",
                    "            <label>URL externa</label>",
                    f"            <input name=\"video_url\" type=\"text\" value=\"{video_url}\">",
                    "          </div>",
                    "          <div class=\"form-field\">",
                    "            <label>Archivo actual</label>",
                    f"            <input type=\"text\" value=\"{file_label}\" readonly>",
                    "          </div>",
                    "        </div>",
                    "        <div class=\"form-row\">",
                    "          <div class=\"form-field\">",
                    "            <label>Reemplazar archivo</label>",
                    "            <input name=\"video_file\" type=\"file\" accept=\"video/mp4,video/webm,video/ogg,image/png,image/jpeg,image/webp\">",
                    "          </div>",
                    "          <div class=\"form-field\">",
                    "            <label>Eliminar archivo actual</label>",
                    "            <label class=\"checkbox-field\"><input type=\"checkbox\" name=\"remove_file\"> Quitar archivo subido</label>",
                    "          </div>",
                    "        </div>",
                    "        <div class=\"admin-actions\">",
                    "          <button class=\"btn glass primary small\" type=\"submit\">Guardar</button>",
                    "        </div>",
                    "      </form>",
                    "      <div class=\"admin-actions\">",
                    "        <form class=\"admin-inline-form\" action=\"/admin/videos/move\" method=\"post\">",
                    f"          <input type=\"hidden\" name=\"id\" value=\"{html.escape(video_id)}\">",
                    "          <input type=\"hidden\" name=\"direction\" value=\"up\">",
                    f"          <button class=\"btn glass ghost small\" type=\"submit\"{move_up_disabled}>Subir</button>",
                    "        </form>",
                    "        <form class=\"admin-inline-form\" action=\"/admin/videos/move\" method=\"post\">",
                    f"          <input type=\"hidden\" name=\"id\" value=\"{html.escape(video_id)}\">",
                    "          <input type=\"hidden\" name=\"direction\" value=\"down\">",
                    f"          <button class=\"btn glass ghost small\" type=\"submit\"{move_down_disabled}>Bajar</button>",
                    "        </form>",
                    "        <form class=\"admin-inline-form\" action=\"/admin/videos/delete\" method=\"post\">",
                    f"          <input type=\"hidden\" name=\"id\" value=\"{html.escape(video_id)}\">",
                    "          <button class=\"btn glass ghost small\" type=\"submit\">Eliminar</button>",
                    "        </form>",
                    "      </div>",
                    "      <span class=\"admin-note\">Etiqueta actual: "
                    f"{tag_display} · Diseño: {layout}</span>",
                    "    </div>",
                    "  </details>",
                    "</li>",
                ]
            )
        )
    return "\n".join(items) if items else "<li class=\"admin-item\">Sin vídeos.</li>"


def render_stats(stats: list[dict]) -> str:
    items = []
    for stat in stats:
        value = html.escape(str(stat.get("value", "")))
        label = html.escape(str(stat.get("label", "")))
        if not value and not label:
            continue
        items.append(
            "\n".join(
                [
                    '<div class="stat glass-card stagger-item">',
                    f"  <span class=\"stat-number\">{value}</span>",
                    f"  <span class=\"stat-label\">{label}</span>",
                    "</div>",
                ]
            )
        )
    return "\n".join(items)


def render_paragraphs(paragraphs: list[str]) -> str:
    return "\n".join([f"<p>{html.escape(text)}</p>" for text in paragraphs if str(text).strip()])


def render_bullets(items: list[str]) -> str:
    return "\n".join([f"<li>{html.escape(text)}</li>" for text in items if str(text).strip()])


def resolve_public_media_url(raw_url: str) -> str:
    value = str(raw_url or "").strip()
    if not value:
        return ""
    if value.startswith(("/", "http://", "https://", "//", "data:", "blob:")):
        return value
    if not MEDIA_BASE_URL:
        return value
    return f"{MEDIA_BASE_URL}/{value.lstrip('/')}"


def render_sponsors(sponsors: list[dict]) -> str:
    cards = []
    for sponsor in sponsors:
        name = html.escape(str(sponsor.get("name", "")))
        logo = html.escape(str(sponsor.get("logo", "")))
        url = html.escape(str(sponsor.get("url", "")).strip())
        if not name or not logo:
            continue
        open_tag = '<div class="sponsor-tile glass-card">'
        close_tag = "</div>"
        if url:
            open_tag = (
                f'<a class="sponsor-tile sponsor-link glass-card" href="{url}" '
                'target="_blank" rel="noopener noreferrer">'
            )
            close_tag = "</a>"
        cards.append(
            "\n".join(
                [
                    open_tag,
                    f"  <img class=\"sponsor-logo\" src=\"{logo}\" alt=\"{name}\" loading=\"lazy\" decoding=\"async\">",
                    f"  <span class=\"sponsor-name\">{name}</span>",
                    "  <p class=\"sponsor-offer\">10% de descuento con el código <strong>FITA10</strong></p>",
                    close_tag,
                ]
            )
        )
    if not cards:
        return ""
    cards_html = "\n".join(cards)
    return "\n".join(
        [
            '<div class="sponsor-marquee stagger-item" aria-label="Patrocinadores colaboradores">',
            '  <div class="sponsor-track">',
            '    <div class="sponsor-loop">',
            cards_html,
            "    </div>",
            '    <div class="sponsor-loop" aria-hidden="true">',
            cards_html,
            "    </div>",
            "  </div>",
            "</div>",
        ]
    )


def render_index(query: dict[str, list[str]], cookie_header: str | None) -> str:
    videos = load_json(VIDEOS_PATH, [])
    content = load_content()
    hero = content.get("hero", {})
    bio = content.get("bio", {})
    program = content.get("program", {})
    contact = content.get("contact", {})
    stats_html = render_stats(content.get("stats", []))
    bio_paragraphs = render_paragraphs(bio.get("paragraphs", []))
    program_bullets = render_bullets(program.get("bullets", []))
    sponsors_html = render_sponsors(content.get("sponsors", []))
    replacements = {
        "VIDEOS": render_video_cards(videos),
        "FORM_ALERT": build_form_alert(query),
        "MEDIA_BASE_URL": html.escape(MEDIA_BASE_URL),
        "HERO_EYEBROW": html.escape(hero.get("eyebrow", "")),
        "HERO_TITLE": html.escape(hero.get("title", "")),
        "HERO_SUBTITLE": html.escape(hero.get("subtitle", "")),
        "HERO_STATS": stats_html,
        "BIO_EYEBROW": html.escape(bio.get("eyebrow", "")),
        "BIO_NAME": html.escape(bio.get("name", "")),
        "BIO_PARAGRAPHS": bio_paragraphs,
        "BIO_SIGNATURE": html.escape(bio.get("signature", "")),
        "BIO_IMAGE": html.escape(bio.get("image", "")),
        "BIO_IMAGE_CAPTION": html.escape(bio.get("image_caption", "")),
        "PROGRAM_TITLE": html.escape(program.get("title", "")),
        "PROGRAM_LEAD": html.escape(program.get("lead", "")),
        "PROGRAM_HIGHLIGHT_TITLE": html.escape(program.get("highlight_title", "")),
        "PROGRAM_HIGHLIGHT_TEXT": html.escape(program.get("highlight_text", "")),
        "PROGRAM_BULLETS": program_bullets,
        "PROGRAM_IMAGE": html.escape(program.get("image", "")),
        "PROGRAM_IMAGE_CAPTION": html.escape(program.get("image_caption", "")),
        "SPONSORS": sponsors_html,
        "CONTACT_WHATSAPP_URL": html.escape(
            "https://wa.me/" + re.sub(r"\D", "", contact.get("phone", ""))
            + "?" + urllib.parse.urlencode({"text": "Hola Rafa, me gustaría conocer tus entrenamientos personalizados."})
        ),
        "CONTACT_EMAIL": html.escape(contact.get("email", "")),
        "CONTACT_PHONE": html.escape(contact.get("phone", "")),
        "CONTACT_CITY": html.escape(contact.get("city", "")),
        "CONTACT_INSTAGRAM": html.escape(contact.get("instagram", "")),
    }
    return render_template(INDEX_TEMPLATE, replacements)


def training_block_label(item_type: str) -> str:
    normalized = normalize_training_block_type(item_type)
    if normalized == "emom":
        return "EMOM"
    if normalized == "unbroken":
        return "Set unbroken"
    return "Superserie"


def render_plan_exercise_editor(prefix: str, item: dict | None = None, compact: bool = False) -> str:
    item = item if isinstance(item, dict) else {}
    wrapper_class = "coachapp-subexercise-row" if compact else "coachapp-exercise-row coachapp-plan-item"
    type_input = "" if compact else f'<input type="hidden" name="{prefix}_type" value="exercise">'
    remove_label = "Quitar ejercicio"
    return "\n".join(
        [
            f'<div class="{wrapper_class}" data-plan-item-type="exercise">',
            type_input,
            '  <div class="coachapp-field is-main">',
            "    <label>Ejercicio</label>",
            f'    <input name="{prefix}_exercise" type="text" value="{html.escape(str(item.get("exercise", "")).strip())}" placeholder="Nombre del ejercicio">',
            "  </div>",
            '  <div class="coachapp-field">',
            "    <label>Series</label>",
            f'    <input name="{prefix}_sets" type="text" value="{html.escape(str(item.get("sets", "")).strip())}" placeholder="4">',
            "  </div>",
            '  <div class="coachapp-field">',
            "    <label>Reps / tiempo</label>",
            f'    <input name="{prefix}_reps" type="text" value="{html.escape(str(item.get("reps", "")).strip())}" placeholder="8-10 / 30s">',
            "  </div>",
            '  <div class="coachapp-field">',
            "    <label>Peso</label>",
            f'    <input name="{prefix}_weight" type="text" value="{html.escape(str(item.get("weight", "")).strip())}" placeholder="Opcional">',
            "  </div>",
            '  <div class="coachapp-field">',
            "    <label>Descanso</label>",
            f'    <input name="{prefix}_rest" type="text" value="{html.escape(str(item.get("rest", "")).strip())}" placeholder="90s">',
            "  </div>",
            '  <div class="coachapp-field is-notes">',
            "    <label>Notas</label>",
            f'    <textarea name="{prefix}_notes" rows="2" placeholder="Técnica, objetivo o ajuste">{html.escape(str(item.get("notes", "")).strip())}</textarea>',
            "  </div>",
            f'  <button type="button" class="coachapp-icon-button" data-remove-plan-item aria-label="{remove_label}" title="{remove_label}">×</button>',
            "</div>",
        ]
    )


def render_plan_block_editor(item: dict, week_index: int, day_index: int, item_index: int) -> str:
    item_type = normalize_training_block_type(item.get("type", "")) or "superset"
    label = training_block_label(item_type)
    prefix = f"week{week_index}_day{day_index}_item{item_index}"
    name = html.escape(str(item.get("name", "")).strip() or label)
    rounds = html.escape(str(item.get("rounds", "")).strip())
    duration = html.escape(str(item.get("duration", "")).strip())
    interval = html.escape(str(item.get("interval", "")).strip())
    rest_between = html.escape(str(item.get("rest_between", "")).strip())
    rest_after = html.escape(str(item.get("rest_after", "")).strip())
    notes = html.escape(str(item.get("notes", "")).strip())
    exercises = item.get("exercises") if isinstance(item.get("exercises"), list) else []
    if not exercises:
        exercises = [{"exercise": "", "sets": "", "reps": "", "weight": "", "rest": "", "notes": ""}]
    child_rows = []
    for sub_index, sub_item in enumerate(exercises, start=1):
        child_rows.append(render_plan_exercise_editor(f"{prefix}_sub{sub_index}", sub_item, compact=True))

    block_meta = []
    if item_type == "emom":
        block_meta.extend(
            [
                (
                    "Duración",
                    f'<input name="{prefix}_duration" type="text" value="{duration}" placeholder="12 min">',
                ),
                (
                    "Cada",
                    f'<input name="{prefix}_interval" type="text" value="{interval}" placeholder="1 min">',
                ),
            ]
        )
    else:
        block_meta.append(("Rondas", f'<input name="{prefix}_rounds" type="text" value="{rounds}" placeholder="3">'))
    if item_type == "superset":
        block_meta.append(
            (
                "Descanso entre vueltas",
                f'<input name="{prefix}_rest_between" type="text" value="{rest_between}" placeholder="60s">',
            )
        )
    elif item_type == "unbroken":
        block_meta.append(
            (
                "Objetivo",
                f'<input name="{prefix}_rest_between" type="text" value="{rest_between}" placeholder="Sin romper / tiempo límite">',
            )
        )
    else:
        block_meta.append(
            (
                "Descanso entre rondas",
                f'<input name="{prefix}_rest_between" type="text" value="{rest_between}" placeholder="Si aplica">',
            )
        )
    block_meta.append(
        (
            "Descanso final",
            f'<input name="{prefix}_rest_after" type="text" value="{rest_after}" placeholder="Antes del siguiente bloque">',
        )
    )
    meta_html = "\n".join(
        "\n".join(
            [
                '<div class="coachapp-field">',
                f"  <label>{field_label}</label>",
                f"  {field_html}",
                "</div>",
            ]
        )
        for field_label, field_html in block_meta
    )
    return "\n".join(
        [
            f'<section class="coachapp-block-card coachapp-plan-item is-{item_type}" data-plan-item-type="{item_type}">',
            f'  <input type="hidden" name="{prefix}_type" value="{item_type}">',
            '  <div class="coachapp-block-head">',
            f'    <span class="coachapp-block-badge">{label}</span>',
            '    <div class="coachapp-field is-main">',
            "      <label>Nombre del bloque</label>",
            f'      <input name="{prefix}_name" type="text" value="{name}" placeholder="{label}">',
            "    </div>",
            f'    <button type="button" class="coachapp-icon-button" data-remove-plan-item aria-label="Quitar {label}" title="Quitar {label}">×</button>',
            "  </div>",
            f'  <div class="coachapp-block-meta">{meta_html}</div>',
            '  <div class="coachapp-field is-notes">',
            "    <label>Notas del bloque</label>",
            f'    <textarea name="{prefix}_notes" rows="2" placeholder="Indicaciones generales del bloque">{notes}</textarea>',
            "  </div>",
            '  <div class="coachapp-subexercise-list">',
            "\n".join(child_rows),
            "  </div>",
            '  <button type="button" class="btn glass ghost small" data-add-sub-exercise>Añadir ejercicio dentro</button>',
            "</section>",
        ]
    )


def render_plan_item_editor(item: dict, week_index: int, day_index: int, item_index: int) -> str:
    item_type = normalize_training_block_type(item.get("type", "")) if isinstance(item, dict) else ""
    if item_type in PLAN_BLOCK_TYPES:
        return render_plan_block_editor(item, week_index, day_index, item_index)
    return render_plan_exercise_editor(f"week{week_index}_day{day_index}_item{item_index}", item)


def render_plan_editor(applications: list[dict], selected_user: str, expanded: bool = False) -> str:
    if not applications:
        return (
            '<div class="admin-card glass-card admin-wide">'
            "<h3>Plan de entrenamiento</h3>"
            '<p class="admin-note">No hay alumnos registrados todavía.</p>'
            "</div>"
        )

    if not selected_user:
        selected_user = applications[0].get("username", "")
    selected_app = find_application(applications, selected_user) if selected_user else None
    if not selected_app and applications:
        selected_user = applications[0].get("username", "")
        selected_app = applications[0]
    plan = normalize_plan((selected_app or {}).get("plan"))
    week_options_html = "".join(
        [f'<option value="{i}">Semana {i}</option>' for i in range(1, len(plan.get("weeks", [])) + 1)]
    )

    selector_items = []
    for app in applications:
        username = app.get("username", "")
        label = html.escape(username)
        href = (
            f"/admin?admin_section=portal&plan_user={urllib.parse.quote(username)}#plan"
        )
        selector_items.append(f'<a class="glass-pill" href="{href}">{label}</a>')
    selector_html = (
        f'<div class="user-selector"><span>Selecciona alumno:</span>{"".join(selector_items)}</div>'
    )
    plan_data = {}
    progress_data = {}
    chat_data = {}
    for app in applications:
        username = app.get("username", "")
        if not username:
            continue
        progress_data[username] = build_progress_payload(app.get("plan", {}))
        chat_data[username] = load_chat_messages(username)
        cleaned_plan = normalize_plan(app.get("plan"))
        for week in cleaned_plan.get("weeks", []):
            week["summary"] = ""
            for day in week.get("days", []):
                day["status"] = ""
                day["status_note"] = ""
                day["feedback"] = ""
                for item in day.get("items", []):
                    if not isinstance(item, dict):
                        continue
                    item["status"] = ""
                    item["status_note"] = ""
                    item["student_note"] = ""
                    if normalize_training_block_type(item.get("type", "")) in PLAN_BLOCK_TYPES:
                        for sub_item in item.get("exercises", []):
                            if not isinstance(sub_item, dict):
                                continue
                            sub_item["status"] = ""
                            sub_item["status_note"] = ""
                            sub_item["student_note"] = ""
        plan_data[username] = cleaned_plan
    plan_json = json.dumps(plan_data, ensure_ascii=True).replace("</", "<\\/")
    progress_json = json.dumps(progress_data, ensure_ascii=True).replace("</", "<\\/")
    chat_json = json.dumps(chat_data, ensure_ascii=True).replace("</", "<\\/")

    week_blocks = []
    for week_index, week in enumerate(plan.get("weeks", []), start=1):
        week_title = html.escape(week.get("title", f"Semana {week_index}"))
        day_cards = []
        for day_index, day in enumerate(week.get("days", []), start=1):
            day_title = html.escape(day.get("title", ""))
            rest_flag = "checked" if day.get("rest") else ""
            card_class = "plan-day-card is-rest" if day.get("rest") else "plan-day-card"
            day_items = day.get("items") if isinstance(day.get("items"), list) else []
            item_editors = []
            for item_index, item in enumerate(day_items, start=1):
                if isinstance(item, dict):
                    item_editors.append(render_plan_item_editor(item, week_index, day_index, item_index))
            items_html = "\n".join(item_editors) if item_editors else '<p class="plan-empty coachapp-empty">Sin ejercicios todavía.</p>'
            day_cards.append(
                "\n".join(
                    [
                        f'<div class="{card_class}" data-week="{week_index}" data-day="{day_index}">',
                        '  <div class="plan-day-head">',
                        f'    <span class="plan-day-label">Día {day_index}</span>',
                        f'    <input class="plan-day-title" data-field="day-title" name="week{week_index}_day{day_index}_title" placeholder="Título del día" value="{day_title}">',
                        '    <label class="plan-rest-toggle">',
                        f'      <input data-field="day-rest" type="checkbox" name="week{week_index}_day{day_index}_rest" {rest_flag}> Descanso',
                        "    </label>",
                        '    <div class="plan-day-actions">',
                        '      <button type="button" class="plan-day-move" data-action="left" aria-label="Mover día a la izquierda" title="Mover día a la izquierda">←</button>',
                        '      <button type="button" class="plan-day-move" data-action="right" aria-label="Mover día a la derecha" title="Mover día a la derecha">→</button>',
                        '      <button type="button" class="plan-day-clear" aria-label="Vaciar día" title="Vaciar día">🧹</button>',
                        "    </div>",
                        "  </div>",
                        f'  <div class="coachapp-items" data-week="{week_index}" data-day="{day_index}">',
                        items_html,
                        "  </div>",
                        '  <div class="coachapp-add-row">',
                        '    <button type="button" class="btn glass ghost small" data-add-exercise>Añadir ejercicio</button>',
                        '    <button type="button" class="btn glass ghost small" data-add-block="superset">Superserie</button>',
                        '    <button type="button" class="btn glass ghost small" data-add-block="emom">EMOM</button>',
                        '    <button type="button" class="btn glass ghost small" data-add-block="unbroken">Unbroken</button>',
                        "  </div>",
                        '  <p class="plan-rest-note">Descanso / movilidad</p>',
                        "</div>",
                    ]
                )
            )
        week_blocks.append(
            "\n".join(
                [
                    f'<div class="plan-week-block" data-week="{week_index}">',
                    '  <div class="plan-week-head">',
                    f'    <div class="plan-week-title-field"><label for="week{week_index}_title">Semana {week_index} - título</label>',
                    f'    <input id="week{week_index}_title" name="week{week_index}_title" type="text" value="{week_title}"></div>',
                    '    <div class="plan-week-actions">',
                    '      <button type="button" class="btn glass ghost small plan-week-toggle" data-open-label="Minimizar" data-closed-label="Maximizar" aria-expanded="true">Minimizar</button>',
                    '      <button type="button" class="btn glass ghost small plan-week-move" data-action="up" title="Subir semana">Subir semana</button>',
                    '      <button type="button" class="btn glass ghost small plan-week-move" data-action="down" title="Bajar semana">Bajar semana</button>',
                    '      <button type="button" class="btn glass ghost small plan-week-action" data-action="duplicate" title="Duplicar semana">Duplicar</button>',
                    '      <button type="button" class="btn glass ghost small plan-week-action" data-action="clear" title="Vaciar semana">Vaciar</button>',
                    "    </div>",
                    "  </div>",
                    '  <div class="plan-days-row">',
                    "\n".join(day_cards),
                    "  </div>",
                    "</div>",
                ]
            )
        )
    progress_card_html = "\n".join(
        [
            '<div class="coach-progress-card">',
            "  <h4>Progreso del alumno</h4>",
            '  <div class="coach-progress-tools">',
            '    <label for="coach_progress_week">Semana</label>',
            '    <select id="coach_progress_week">',
            week_options_html,
            "    </select>",
            (
                '    <a id="coach_week_report_link" class="btn glass ghost small" '
                f'href="/admin/week/report.pdf?username={urllib.parse.quote(selected_user)}&amp;week=1" '
                'target="_blank" rel="noopener">Descargar PDF semanal</a>'
            ),
            "  </div>",
            '  <div class="coach-progress-content">',
            '    <div id="coach_progress_donut" class="coach-progress-donut"><span id="coach_progress_pct">0%</span></div>',
            '    <div class="coach-progress-kpis">',
            '      <span class="ok">✓ Completados: <strong id="coach_progress_done">0</strong></span>',
            '      <span class="bad">✕ Fallados: <strong id="coach_progress_missed">0</strong></span>',
            '      <span class="wait">⏳ Pendientes: <strong id="coach_progress_pending">0</strong></span>',
            "    </div>",
            "  </div>",
            "</div>",
        ]
    )
    chat_panel_html = render_chat_panel(selected_user, "admin") if selected_user else ""
    open_attr = " open" if expanded else ""

    return "\n".join(
        [
            '<div id="plan" class="admin-card glass-card admin-wide">',
            f'  <details class="admin-collapsible admin-main-collapsible"{open_attr}>',
            '    <summary class="admin-collapsible-summary admin-main-summary">',
            '      <div class="admin-collapsible-main">',
            "        <strong>Plan de entrenamiento por alumno</strong>",
            f"        <span>Alumno actual: {html.escape(selected_user)}</span>",
            "      </div>",
            '      <span class="admin-collapsible-tag">Plan</span>',
            "    </summary>",
            '    <div class="admin-collapsible-content">',
            '      <div class="plan-editor">',
            selector_html,
            progress_card_html,
            "  <div class=\"plan-tools\">",
            "    <div class=\"plan-tool-row\">",
            f"      <span class=\"plan-current-user\">Alumno actual: <strong>{html.escape(selected_user)}</strong></span>",
            "      <label for=\"plan_user_select\">Cambiar alumno:</label>",
            "      <select id=\"plan_user_select\">"
            + "".join(
                [
                    (
                        f'<option value="{html.escape(app.get("username",""))}"'
                        f'{" selected" if app.get("username","") == selected_user else ""}>'
                        f'{html.escape(app.get("username",""))}</option>'
                    )
                    for app in applications
                ]
            )
            + "</select>",
            '      <button type="button" class="btn glass ghost small" id="load_user_btn">Cargar</button>',
            "      <span class=\"plan-tool-note\">Guarda antes de cambiar para no perder cambios.</span>",
            "    </div>",
            "    <div class=\"plan-tool-row\">",
            '      <button type="button" class="btn glass ghost small" id="collapse_weeks_btn">Minimizar semanas</button>',
            '      <button type="button" class="btn glass ghost small" id="expand_weeks_btn">Maximizar semanas</button>',
            "      <span class=\"plan-tool-note\">Oculta o muestra semanas para reducir el largo de la página.</span>",
            "    </div>",
            '    <details class="plan-tools-advanced">',
            "      <summary>Herramientas avanzadas (copiar y mover)</summary>",
            "    <div class=\"plan-tool-row\">",
            "      <label>Copiar semana:</label>",
            "      <select id=\"copy_plan_user\">"
            + "".join([f'<option value="{html.escape(app.get("username",""))}">{html.escape(app.get("username",""))}</option>' for app in applications])
            + "</select>",
            "      <select id=\"copy_plan_week\">"
            + week_options_html
            + "</select>",
            "      <span>→</span>",
            "      <select id=\"copy_target_user\">"
            + "".join(
                [
                    (
                        f'<option value="{html.escape(app.get("username",""))}"'
                        f'{" selected" if app.get("username","") == selected_user else ""}>'
                        f'{html.escape(app.get("username",""))}</option>'
                    )
                    for app in applications
                ]
            )
            + "</select>",
            "      <select id=\"copy_target_week\">"
            + week_options_html
            + "</select>",
            '      <button type="button" class="btn glass ghost small" id="copy_week_btn">Copiar</button>',
            "    </div>",
            "    <div class=\"plan-tool-row\">",
            "      <label>Copiar día:</label>",
            "      <select id=\"copy_day_user\">"
            + "".join([f'<option value="{html.escape(app.get("username",""))}">{html.escape(app.get("username",""))}</option>' for app in applications])
            + "</select>",
            "      <select id=\"copy_day_week\">"
            + week_options_html
            + "</select>",
            "      <select id=\"copy_day_day\">"
            + "".join([f'<option value="{i}">Día {i}</option>' for i in range(1, 8)])
            + "</select>",
            "      <span>→</span>",
            "      <select id=\"copy_day_target_user\">"
            + "".join(
                [
                    (
                        f'<option value="{html.escape(app.get("username",""))}"'
                        f'{" selected" if app.get("username","") == selected_user else ""}>'
                        f'{html.escape(app.get("username",""))}</option>'
                    )
                    for app in applications
                ]
            )
            + "</select>",
            "      <select id=\"copy_day_target_week\">"
            + week_options_html
            + "</select>",
            "      <select id=\"copy_day_target_day\">"
            + "".join([f'<option value="{i}">Día {i}</option>' for i in range(1, 8)])
            + "</select>",
            '      <button type="button" class="btn glass ghost small" id="copy_day_btn">Copiar</button>',
            "    </div>",
            "    <div class=\"plan-tool-row\">",
            "      <label>Mover día:</label>",
            "      <select id=\"move_day_week_from\">"
            + week_options_html
            + "</select>",
            "      <select id=\"move_day_from\">"
            + "".join([f'<option value="{i}">Día {i}</option>' for i in range(1, 8)])
            + "</select>",
            "      <span>→</span>",
            "      <select id=\"move_day_week_to\">"
            + week_options_html
            + "</select>",
            "      <select id=\"move_day_to\">"
            + "".join([f'<option value="{i}">Día {i}</option>' for i in range(1, 8)])
            + "</select>",
            '      <button type="button" class="btn glass ghost small" id="move_day_btn">Mover</button>',
            '      <button type="button" class="btn glass ghost small" id="clear_day_btn">Vaciar destino</button>',
            "    </div>",
            "    </details>",
            "  </div>",
            "  <form class=\"admin-form\" action=\"/admin/plan/update\" method=\"post\">",
            f"    <input type=\"hidden\" name=\"username\" value=\"{html.escape(selected_user)}\">",
            '    <div class="form-field">',
            "      <label for=\"plan_title\">Título del plan</label>",
            f"      <input id=\"plan_title\" name=\"plan_title\" type=\"text\" value=\"{html.escape(plan.get('title', 'Plan de entrenamiento'))}\">",
            "    </div>",
            '    <div class="plan-weeks-row">',
            "\n".join(week_blocks),
            "    </div>",
            "    <button class=\"btn glass primary\" type=\"submit\">Guardar plan</button>",
            "  </form>",
            chat_panel_html,
            f'  <script type="application/json" id="plan-data">{plan_json}</script>',
            f'  <script type="application/json" id="plan-progress-data">{progress_json}</script>',
            f'  <script type="application/json" id="coach-chat-data">{chat_json}</script>',
            "      </div>",
            "    </div>",
            "  </details>",
            "</div>",
        ]
    )


def render_content_form(content: dict) -> str:
    hero = content.get("hero", {})
    bio = content.get("bio", {})
    program = content.get("program", {})
    contact = content.get("contact", {})
    stats_text = "\n".join(
        [f"{stat.get('value','')} | {stat.get('label','')}" for stat in content.get("stats", [])]
    )
    bio_paragraphs = "\n".join([str(p) for p in bio.get("paragraphs", [])])
    program_bullets = "\n".join([str(b) for b in program.get("bullets", [])])
    sponsors_text = "\n".join(
        [
            (
                f"{sponsor.get('name','')} | {sponsor.get('logo','')} | {sponsor.get('url','')}"
                if str(sponsor.get("url", "")).strip()
                else f"{sponsor.get('name','')} | {sponsor.get('logo','')}"
            )
            for sponsor in content.get("sponsors", [])
        ]
    )

    return "\n".join(
        [
            '<div class="admin-card glass-card admin-wide">',
            '  <details class="admin-collapsible admin-main-collapsible">',
            '    <summary class="admin-collapsible-summary admin-main-summary">',
            '      <div class="admin-collapsible-main">',
            "        <strong>Contenido de la web principal</strong>",
            "        <span>Hero, bio, programa, contacto y patrocinadores</span>",
            "      </div>",
            '      <span class="admin-collapsible-tag">Editar</span>',
            "    </summary>",
            '    <div class="admin-collapsible-content">',
            "      <form class=\"admin-form\" action=\"/admin/content\" method=\"post\" enctype=\"multipart/form-data\">",
            '    <div class="form-section">',
            "      <h4>Hero</h4>",
            '      <div class="form-row">',
            '        <div class="form-field">',
            "          <label for=\"hero_eyebrow\">Eyebrow</label>",
            f"          <input id=\"hero_eyebrow\" name=\"hero_eyebrow\" type=\"text\" value=\"{html.escape(hero.get('eyebrow',''))}\">",
            "        </div>",
            '        <div class="form-field">',
            "          <label for=\"hero_title\">Título</label>",
            f"          <input id=\"hero_title\" name=\"hero_title\" type=\"text\" value=\"{html.escape(hero.get('title',''))}\">",
            "        </div>",
            "      </div>",
            '      <div class="form-field">',
            "        <label for=\"hero_subtitle\">Subtítulo</label>",
            f"        <textarea id=\"hero_subtitle\" name=\"hero_subtitle\" rows=\"3\">{html.escape(hero.get('subtitle',''))}</textarea>",
            "      </div>",
            '      <div class="form-field">',
            "        <label for=\"hero_stats\">Stats (una línea por stat: valor | label)</label>",
            f"        <textarea id=\"hero_stats\" name=\"hero_stats\" rows=\"3\">{html.escape(stats_text)}</textarea>",
            "      </div>",
            "    </div>",
            '    <div class="form-section">',
            "      <h4>Bio</h4>",
            '      <div class="form-row">',
            '        <div class="form-field">',
            "          <label for=\"bio_eyebrow\">Eyebrow</label>",
            f"          <input id=\"bio_eyebrow\" name=\"bio_eyebrow\" type=\"text\" value=\"{html.escape(bio.get('eyebrow',''))}\">",
            "        </div>",
            '        <div class="form-field">',
            "          <label for=\"bio_name\">Nombre</label>",
            f"          <input id=\"bio_name\" name=\"bio_name\" type=\"text\" value=\"{html.escape(bio.get('name',''))}\">",
            "        </div>",
            "      </div>",
            '      <div class="form-field">',
            "        <label for=\"bio_paragraphs\">Párrafos (uno por línea)</label>",
            f"        <textarea id=\"bio_paragraphs\" name=\"bio_paragraphs\" rows=\"5\">{html.escape(bio_paragraphs)}</textarea>",
            "      </div>",
            '      <div class="form-row">',
            '        <div class="form-field">',
            "          <label for=\"bio_signature\">Firma</label>",
            f"          <input id=\"bio_signature\" name=\"bio_signature\" type=\"text\" value=\"{html.escape(bio.get('signature',''))}\">",
            "        </div>",
            '        <div class="form-field">',
            "          <label for=\"bio_image\">Imagen (ruta o URL)</label>",
            f"          <input id=\"bio_image\" name=\"bio_image\" type=\"text\" value=\"{html.escape(bio.get('image',''))}\">",
            "        </div>",
            "      </div>",
            '      <div class="form-field">',
            "        <label for=\"bio_image_file\">Subir imagen Bio (jpg/png/webp)</label>",
            "        <input id=\"bio_image_file\" name=\"bio_image_file\" type=\"file\" accept=\"image/png,image/jpeg,image/webp\">",
            "      </div>",
            '      <div class="form-field">',
            "        <label for=\"bio_image_caption\">Caption de la imagen</label>",
            f"        <input id=\"bio_image_caption\" name=\"bio_image_caption\" type=\"text\" value=\"{html.escape(bio.get('image_caption',''))}\">",
            "      </div>",
            "    </div>",
            '    <div class="form-section">',
            "      <h4>Programa</h4>",
            '      <div class="form-row">',
            '        <div class="form-field">',
            "          <label for=\"program_title\">Título</label>",
            f"          <input id=\"program_title\" name=\"program_title\" type=\"text\" value=\"{html.escape(program.get('title',''))}\">",
            "        </div>",
            '        <div class="form-field">',
            "          <label for=\"program_image\">Imagen (ruta o URL)</label>",
            f"          <input id=\"program_image\" name=\"program_image\" type=\"text\" value=\"{html.escape(program.get('image',''))}\">",
            "        </div>",
            "      </div>",
            '      <div class="form-field">',
            "        <label for=\"program_image_file\">Subir imagen Programa (jpg/png/webp)</label>",
            "        <input id=\"program_image_file\" name=\"program_image_file\" type=\"file\" accept=\"image/png,image/jpeg,image/webp\">",
            "      </div>",
            '      <div class="form-field">',
            "        <label for=\"program_lead\">Lead</label>",
            f"        <textarea id=\"program_lead\" name=\"program_lead\" rows=\"3\">{html.escape(program.get('lead',''))}</textarea>",
            "      </div>",
            '      <div class="form-row">',
            '        <div class="form-field">',
            "          <label for=\"program_highlight_title\">Título destacado</label>",
            f"          <input id=\"program_highlight_title\" name=\"program_highlight_title\" type=\"text\" value=\"{html.escape(program.get('highlight_title',''))}\">",
            "        </div>",
            '        <div class="form-field">',
            "          <label for=\"program_highlight_text\">Texto destacado</label>",
            f"          <input id=\"program_highlight_text\" name=\"program_highlight_text\" type=\"text\" value=\"{html.escape(program.get('highlight_text',''))}\">",
            "        </div>",
            "      </div>",
            '      <div class="form-row">',
            '        <div class="form-field">',
            "          <label for=\"program_bullets\">Bullets (uno por línea)</label>",
            f"          <textarea id=\"program_bullets\" name=\"program_bullets\" rows=\"4\">{html.escape(program_bullets)}</textarea>",
            "        </div>",
            '        <div class="form-field">',
            "          <label for=\"program_image_caption\">Caption de la imagen</label>",
            f"          <input id=\"program_image_caption\" name=\"program_image_caption\" type=\"text\" value=\"{html.escape(program.get('image_caption',''))}\">",
            "        </div>",
            "      </div>",
            "    </div>",
            '    <div class="form-section">',
            "      <h4>Contacto</h4>",
            '      <div class="form-row">',
            '        <div class="form-field">',
            "          <label for=\"contact_email\">Email</label>",
            f"          <input id=\"contact_email\" name=\"contact_email\" type=\"email\" value=\"{html.escape(contact.get('email',''))}\">",
            "        </div>",
            '        <div class="form-field">',
            "          <label for=\"contact_phone\">Teléfono</label>",
            f"          <input id=\"contact_phone\" name=\"contact_phone\" type=\"text\" value=\"{html.escape(contact.get('phone',''))}\">",
            "        </div>",
            "      </div>",
            '      <div class="form-row">',
            '        <div class="form-field">',
            "          <label for=\"contact_city\">Ciudad</label>",
            f"          <input id=\"contact_city\" name=\"contact_city\" type=\"text\" value=\"{html.escape(contact.get('city',''))}\">",
            "        </div>",
            '        <div class="form-field">',
            "          <label for=\"contact_instagram\">Instagram</label>",
            f"          <input id=\"contact_instagram\" name=\"contact_instagram\" type=\"text\" value=\"{html.escape(contact.get('instagram',''))}\">",
            "        </div>",
            "      </div>",
            "    </div>",
            '    <div class="form-section">',
            "      <h4>Patrocinadores</h4>",
            '      <div class="form-field">',
            "        <label for=\"sponsors\">Lista (nombre | ruta-logo | enlace-opcional)</label>",
            f"        <textarea id=\"sponsors\" name=\"sponsors\" rows=\"3\">{html.escape(sponsors_text)}</textarea>",
            "      </div>",
            "    </div>",
            "        <button class=\"btn glass primary\" type=\"submit\">Guardar contenido</button>",
            "      </form>",
            "    </div>",
            "  </details>",
            "</div>",
        ]
    )


def render_admin_page(query: dict[str, list[str]]) -> str:
    section = resolve_admin_section(query)
    selected_user = (query.get("plan_user") or [""])[0]
    status = (query.get("status") or [""])[0]
    events = load_json(EVENTS_PATH, [])
    videos = load_json(VIDEOS_PATH, [])
    content = load_content()
    applications = load_applications()
    storage_status = get_storage_status()
    plan_expanded = bool(selected_user or status in {"plan_saved", "training_pdf_imported", "training_file_imported"})
    replacements = {
        "ADMIN_MESSAGE": build_admin_alert(query),
        "ADMIN_INICIO_TAB_ACTIVE": "is-active" if section == "inicio" else "",
        "ADMIN_PORTAL_TAB_ACTIVE": "is-active" if section == "portal" else "",
        "ADMIN_INICIO_PANEL_HIDDEN": "" if section == "inicio" else "hidden",
        "ADMIN_PORTAL_PANEL_HIDDEN": "" if section == "portal" else "hidden",
        "COACH_DASHBOARD": render_coach_dashboard(applications, storage_status),
        "PLAN_EDITOR": render_plan_editor(applications, selected_user, expanded=plan_expanded),
        "CONTENT_FORM": render_content_form(content),
        "EVENT_LIST": render_event_list(events),
        "VIDEO_LIST": render_video_list(videos),
        "APPLICATION_LIST": render_application_list(applications),
        "VISIT_METRICS": render_visit_metrics(),
    }
    return render_template(ADMIN_TEMPLATE, replacements)


def render_login_page(error: str | None = None) -> str:
    message = ""
    if error:
        message = f'<div class="form-alert error">{html.escape(error)}</div>'
    return "\n".join(
        [
            "<!doctype html>",
            "<html lang=\"es\">",
            "  <head>",
            "    <meta charset=\"utf-8\">",
            "    <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">",
            "    <title>Acceso admin - AuraCalistenia</title>",
            "    <link rel=\"preconnect\" href=\"https://fonts.googleapis.com\">",
            "    <link rel=\"preconnect\" href=\"https://fonts.gstatic.com\" crossorigin>",
            "    <link href=\"https://fonts.googleapis.com/css2?family=Bebas+Neue&family=Space+Grotesk:wght@300;400;500;600;700&display=swap\" rel=\"stylesheet\">",
            "    <link rel=\"stylesheet\" href=\"/styles.css?v=20260910-week-report\">",
            "  </head>",
            "  <body class=\"admin-body\">",
            "    <div class=\"noise\" aria-hidden=\"true\"></div>",
            "    <header class=\"nav\">",
            "      <div class=\"nav-inner\">",
            "        <nav class=\"nav-group nav-left\"></nav>",
            "        <a class=\"nav-brand\" href=\"/\" aria-label=\"AuraCalistenia\">",
            "          <span class=\"brand-mark\" aria-hidden=\"true\"></span>",
            "        </a>",
            "        <nav class=\"nav-group nav-right\">",
            "          <a href=\"/\">Inicio</a>",
            "        </nav>",
            "        <nav class=\"nav-group nav-compact\" aria-label=\"Navegación\">",
            "          <a href=\"/\">Inicio</a>",
            "        </nav>",
            "      </div>",
            "    </header>",
            "    <main class=\"section\">",
            "      <div class=\"admin-login glass-card\">",
            "        <h2>Acceso admin</h2>",
            f"        {message}",
            "        <form class=\"admin-form\" action=\"/admin/login\" method=\"post\">",
            "          <div class=\"form-field\">",
            "            <label for=\"admin_user\">Usuario</label>",
            "            <input id=\"admin_user\" name=\"username\" type=\"text\" required>",
            "          </div>",
            "          <div class=\"form-field\">",
            "            <label for=\"admin_pass\">Contraseña</label>",
            "            <input id=\"admin_pass\" name=\"password\" type=\"password\" required>",
            "          </div>",
            "          <button class=\"btn glass primary\" type=\"submit\">Entrar</button>",
            "        </form>",
            "      </div>",
            "    </main>",
            "    <script src=\"/script.js?v=20260927-admin-week-report-2\"></script>",
            "  </body>",
            "</html>",
        ]
    )


def render_portal_page(query: dict[str, list[str]], cookie_header: str | None) -> str:
    access_status = (query.get("access") or [""])[0]
    user_alert = build_access_alert(access_status, "user")
    portal_user = get_session_user(cookie_header, USER_SESSION_COOKIE, "user")
    if not portal_user:
        forgot_block = render_forgot_password_block("portal")
        login_card = "\n".join(
            [
                '<div class="portal-card glass-card stagger-item">',
                "  <h3>Acceso a tu Área Privada</h3>",
                "  <p>Introduce tu usuario y contraseña para ver tu plan.</p>",
                f"  {user_alert}" if user_alert else "",
                "  <form class=\"admin-form\" action=\"/login\" method=\"post\">",
                "    <div class=\"form-field\">",
                "      <label for=\"portal_user\">Usuario</label>",
                "      <input id=\"portal_user\" name=\"username\" type=\"text\" required>",
                "    </div>",
                "    <div class=\"form-field\">",
                "      <label for=\"portal_pass\">Contraseña</label>",
                "      <input id=\"portal_pass\" name=\"password\" type=\"password\" required>",
                "    </div>",
                "    <button class=\"btn glass primary\" type=\"submit\">Entrar</button>",
                "  </form>",
                forgot_block,
                "</div>",
            ]
        )
        return render_template(
            PORTAL_TEMPLATE,
            {
                "PORTAL_CONTENT": login_card,
                "PORTAL_VIEW_CLASS": "portal-login-view",
                "PORTAL_NAV_ACTIONS": "",
                "PORTAL_HOME_HREF": "/",
            },
        )

    applications = load_applications()
    app = find_application(applications, portal_user) or {}
    week_param = (query.get("week") or [""])[0]
    try:
        active_week = int(week_param)
    except (TypeError, ValueError):
        active_week = None
    plan_html = render_training_plan(app.get("plan", {}), active_week=active_week)
    chat_html = render_chat_panel(portal_user, "user")
    skill = html.escape(app.get("skill", "Sin datos"))
    level = html.escape(app.get("level", ""))
    goal = html.escape(app.get("goal", ""))
    summary = "\n".join(
        [
            '<div class="portal-card glass-card stagger-item">',
            "  <h3>Plan activo</h3>",
            f"  {user_alert}" if user_alert else "",
            f"  <p>Bienvenido, {html.escape(portal_user)}.</p>",
            "  <div class=\"portal-meta\">",
            f"    <span>Skill: {skill}</span>",
            f"    <span>Objetivo: {goal or 'Sin datos'}</span>",
            f"    <span>Nivel: {level or 'Sin datos'}</span>",
            "  </div>",
            "</div>",
        ]
    )

    nav_actions = "\n".join(
        [
            '<form class="nav-logout-form" action="/logout" method="post">',
            '  <button class="btn nav-logout-btn" type="submit">Cerrar sesión</button>',
            "</form>",
        ]
    )

    portal_content = "\n".join(
        [
            '<div class="access-grid" data-stagger>',
            summary,
            "</div>",
            '<details class="portal-collapsible" open>',
            "  <summary>Plan de entrenamiento</summary>",
            f"  {plan_html}",
            "</details>",
            '<details class="portal-collapsible">',
            "  <summary>Chat con tu entrenador</summary>",
            f"  {chat_html}",
            "</details>",
        ]
    )
    return render_template(
        PORTAL_TEMPLATE,
        {
            "PORTAL_CONTENT": portal_content,
            "PORTAL_NAV_ACTIONS": nav_actions,
            "PORTAL_VIEW_CLASS": "portal-active-view",
            "PORTAL_HOME_HREF": "/portal",
        },
    )


def parse_post_data(handler: SimpleHTTPRequestHandler) -> tuple[dict[str, str], dict[str, UploadedFile]]:
    content_type = handler.headers.get("Content-Type", "")
    length = int(handler.headers.get("Content-Length", 0))
    if content_type.startswith("multipart/form-data"):
        raw_body = handler.rfile.read(length)
        header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
        message = BytesParser(policy=default).parsebytes(header + raw_body)
        data: dict[str, str] = {}
        files: dict[str, UploadedFile] = {}
        for part in message.iter_parts():
            if part.get_content_disposition() != "form-data":
                continue
            name = part.get_param("name", header="content-disposition")
            if not name:
                continue
            filename = part.get_filename()
            payload = part.get_payload(decode=True) or b""
            if filename:
                files[name] = UploadedFile(filename=filename, file=BytesIO(payload))
            else:
                charset = part.get_content_charset() or "utf-8"
                data[name] = payload.decode(charset, errors="replace")
        return data, files

    body = handler.rfile.read(length).decode("utf-8")
    parsed = urllib.parse.parse_qs(body)
    data = {key: values[0] if values else "" for key, values in parsed.items()}
    return data, {}


def parse_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def parse_pair_lines(text: str) -> list[tuple[str, str]]:
    pairs = []
    for line in parse_lines(text):
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 2:
            continue
        pairs.append((parts[0], parts[1]))
    return pairs


def parse_sponsor_lines(text: str) -> list[dict]:
    sponsors = []
    for line in parse_lines(text):
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 2:
            continue
        name, logo = parts[0], parts[1]
        url = parts[2] if len(parts) > 2 else ""
        if not name or not logo:
            continue
        sponsor = {"name": name, "logo": logo}
        if url:
            sponsor["url"] = url
        sponsors.append(sponsor)
    return sponsors


def parse_day_items(text: str) -> list[dict]:
    items = []
    current_block = None
    for line in parse_lines(text):
        child_line = line.startswith("-")
        if child_line:
            line = line[1:].strip()
        parts = [part.strip() for part in line.split("|")]
        block_type = normalize_training_block_type(parts[0] if parts else "")
        if block_type in PLAN_BLOCK_TYPES:
            name = parts[1] if len(parts) > 1 else ""
            if block_type == "emom":
                current_block = {
                    "type": "emom",
                    "name": name or "EMOM",
                    "duration": parts[2] if len(parts) > 2 else "",
                    "interval": parts[3] if len(parts) > 3 else "",
                    "rest_after": parts[4] if len(parts) > 4 else "",
                    "notes": parts[5] if len(parts) > 5 else "",
                    "exercises": [],
                }
            elif block_type == "unbroken":
                current_block = {
                    "type": "unbroken",
                    "name": name or "Set unbroken",
                    "rounds": parts[2] if len(parts) > 2 else "",
                    "rest_between": parts[3] if len(parts) > 3 else "",
                    "rest_after": parts[4] if len(parts) > 4 else "",
                    "notes": parts[5] if len(parts) > 5 else "",
                    "exercises": [],
                }
            else:
                current_block = {
                    "type": "superset",
                    "name": name or "Superserie",
                    "rounds": parts[2] if len(parts) > 2 else "",
                    "rest_between": parts[3] if len(parts) > 3 else "",
                    "rest_after": parts[4] if len(parts) > 4 else "",
                    "notes": parts[5] if len(parts) > 5 else "",
                    "exercises": [],
                }
            items.append(current_block)
            continue

        while len(parts) < 6:
            parts.append("")
        exercise, sets, reps, weight, rest, notes = parts[:6]
        if not exercise:
            continue
        parsed_item = {
            "exercise": exercise,
            "sets": sets,
            "reps": reps,
            "weight": weight,
            "rest": rest,
            "notes": notes,
        }
        if child_line and current_block is not None:
            current_block["exercises"].append(parsed_item)
        else:
            current_block = None
            items.append(parsed_item)
    return items


def slugify_username(value: str, fallback: str = "alumno") -> str:
    normalized = unicodedata.normalize("NFKD", str(value or ""))
    ascii_value = normalized.encode("ascii", "ignore").decode("ascii").lower()
    cleaned = re.sub(r"[^a-z0-9]+", ".", ascii_value).strip(".")
    return cleaned or fallback


def split_structured_fields(value: str) -> list[str]:
    return [part.strip() for part in str(value or "").split("|")]


def clean_cell_value(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def normalize_column_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", str(value or ""))
    ascii_value = normalized.encode("ascii", "ignore").decode("ascii").upper()
    return re.sub(r"[^A-Z0-9]+", "_", ascii_value).strip("_")


def first_row_value(row: dict[str, str], *keys: str) -> str:
    for key in keys:
        value = row.get(normalize_column_name(key), "")
        if str(value).strip():
            return str(value).strip()
    return ""


def parse_positive_number(value: str) -> int | None:
    match = re.search(r"\d+", str(value or ""))
    if not match:
        return None
    number = int(match.group(0))
    return number if number > 0 else None


def read_training_spreadsheet_rows(upload: UploadedFile) -> list[dict[str, str]]:
    suffix = Path(upload.filename or "").suffix.lower()
    upload.file.seek(0)
    if suffix == ".csv":
        raw = upload.file.read()
        text = raw.decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(text.splitlines(), delimiter=detect_csv_delimiter(text[:4096]))
        rows = []
        for source in reader:
            row = {normalize_column_name(key): clean_cell_value(value) for key, value in (source or {}).items()}
            if any(row.values()):
                rows.append(row)
        return rows
    if suffix == ".xlsx":
        if load_workbook is None:
            raise RuntimeError("openpyxl no está instalado.")
        workbook = load_workbook(upload.file, read_only=True, data_only=True)
        sheet = workbook.active
        header: list[str] = []
        rows = []
        for raw_row in sheet.iter_rows(values_only=True):
            values = [clean_cell_value(value) for value in raw_row]
            if not any(values):
                continue
            if not header:
                header = [normalize_column_name(value) for value in values]
                continue
            row = {
                header[index]: values[index] if index < len(values) else ""
                for index in range(len(header))
                if header[index]
            }
            if any(row.values()):
                rows.append(row)
        return rows
    raise ValueError("Formato de hoja no soportado.")


def make_plan_item_from_row(row: dict[str, str]) -> dict:
    return {
        "exercise": first_row_value(row, "NOMBRE", "EJERCICIO", "EXERCISE"),
        "sets": first_row_value(row, "SERIES", "SETS"),
        "reps": first_row_value(row, "REPS_TIEMPO", "REPS", "REPETICIONES", "TIEMPO"),
        "weight": first_row_value(row, "CARGA", "PESO", "WEIGHT"),
        "rest": first_row_value(row, "DESCANSO", "REST"),
        "notes": first_row_value(row, "NOTAS", "NOTES", "COMENTARIO"),
    }


def make_training_block_from_row(row: dict[str, str], block_type: str) -> dict:
    label = training_block_label(block_type)
    return {
        "type": block_type,
        "name": first_row_value(row, "NOMBRE", "BLOQUE") or label,
        "rounds": first_row_value(row, "RONDAS", "ROUNDS"),
        "duration": first_row_value(row, "DURACION", "DURACIÓN", "DURATION"),
        "interval": first_row_value(row, "INTERVALO", "CADA", "INTERVAL"),
        "rest_between": first_row_value(row, "DESCANSO_ENTRE", "DESCANSO_ENTRE_SERIES", "OBJETIVO"),
        "rest_after": first_row_value(row, "DESCANSO_FINAL", "REST_AFTER"),
        "notes": first_row_value(row, "NOTAS", "NOTES", "COMENTARIO"),
        "exercises": [],
    }


def parse_training_spreadsheet(upload: UploadedFile) -> tuple[str, dict]:
    rows = read_training_spreadsheet_rows(upload)
    if not rows:
        raise ValueError("Hoja vacía.")
    username = ""
    plan_title = "Plan importado"
    weeks_by_number: dict[int, dict] = {}
    current_block_by_day: dict[tuple[int, int], dict] = {}
    block_by_day_name: dict[tuple[int, int, str], dict] = {}

    def ensure_week(week_number: int, row: dict[str, str]) -> dict:
        week = weeks_by_number.get(week_number)
        if week is None:
            week_title = first_row_value(row, "TITULO_SEMANA", "TÍTULO_SEMANA", "SEMANA_TITULO")
            week = {"number": week_number, "title": week_title, "summary": "", "days": {}}
            weeks_by_number[week_number] = week
        if not week.get("title"):
            week["title"] = first_row_value(row, "TITULO_SEMANA", "TÍTULO_SEMANA", "SEMANA_TITULO")
        objective = first_row_value(row, "OBJETIVO_SEMANA", "OBJETIVO", "OBJETIVO_DEL_BLOQUE")
        if objective and not str(week.get("summary", "")).strip():
            week["summary"] = objective
        return week

    def ensure_day(week: dict, day_number: int, row: dict[str, str]) -> dict:
        days = week.setdefault("days", {})
        day = days.get(day_number)
        if day is None:
            day = {
                "title": first_row_value(row, "TITULO_DIA", "TÍTULO_DIA", "DIA_TITULO"),
                "rest": False,
                "items": [],
                "status": "",
                "status_note": "",
                "feedback": "",
            }
            days[day_number] = day
        if not day.get("title"):
            day["title"] = first_row_value(row, "TITULO_DIA", "TÍTULO_DIA", "DIA_TITULO")
        return day

    for row in rows:
        if not username:
            username = first_row_value(row, "ALUMNO", "USUARIO")
        if plan_title == "Plan importado":
            plan_title = first_row_value(row, "PLAN", "BLOQUE_PLAN", "TITULO") or plan_title
        week_number = parse_positive_number(first_row_value(row, "SEMANA", "WEEK")) or 1
        day_number = parse_positive_number(first_row_value(row, "DIA", "DÍA", "DAY")) or 1
        week = ensure_week(week_number, row)
        day = ensure_day(week, day_number, row)
        raw_type = first_row_value(row, "TIPO", "TYPE").upper()
        block_type = normalize_training_block_type(raw_type)
        block_name = first_row_value(row, "BLOQUE", "BLOQUE_PADRE")
        exercise_name = first_row_value(row, "NOMBRE", "EJERCICIO", "EXERCISE")
        if raw_type in {"DESCANSO", "REST"}:
            day["rest"] = True
            day["items"] = []
            continue
        if block_type in PLAN_BLOCK_TYPES:
            block = make_training_block_from_row(row, block_type)
            day["items"].append(block)
            key = (week_number, day_number)
            current_block_by_day[key] = block
            block_by_day_name[(week_number, day_number, block["name"].strip().lower())] = block
            continue
        if not exercise_name:
            continue
        item = make_plan_item_from_row(row)
        target_block = None
        if block_name:
            target_block = block_by_day_name.get((week_number, day_number, block_name.strip().lower()))
        if target_block is None and raw_type in {"EJERCICIO_BLOQUE", "BLOQUE_EJERCICIO", "BLOCK_EXERCISE"}:
            target_block = current_block_by_day.get((week_number, day_number))
        if target_block is not None:
            target_block.setdefault("exercises", []).append(item)
        else:
            day["items"].append(item)
            current_block_by_day.pop((week_number, day_number), None)

    if not weeks_by_number:
        raise ValueError("No se encontraron semanas.")
    cleaned_weeks = []
    for week_number in sorted(weeks_by_number):
        week = weeks_by_number[week_number]
        day_map = week.get("days") if isinstance(week.get("days"), dict) else {}
        max_day = max(7, *(day_map.keys() if day_map else [0]))
        cleaned_days = []
        for day_number in range(1, max_day + 1):
            cleaned_days.append(normalize_plan_day(day_map.get(day_number, {"title": "", "items": []})))
        cleaned_weeks.append(
            {
                "number": week_number,
                "title": str(week.get("title", "")).strip(),
                "summary": str(week.get("summary", "")).strip(),
                "days": cleaned_days,
            }
        )
    return username.strip(), {"title": plan_title, "weeks": cleaned_weeks}


def make_plan_item_from_parts(parts: list[str]) -> dict:
    padded = list(parts)
    while len(padded) < 6:
        padded.append("")
    exercise, sets, reps, weight, rest, notes = padded[:6]
    return {
        "exercise": exercise.strip(),
        "sets": sets.strip(),
        "reps": reps.strip(),
        "weight": weight.strip(),
        "rest": rest.strip(),
        "notes": notes.strip(),
    }


def is_training_document_control_line(line: str) -> bool:
    cleaned = str(line or "").strip()
    if not cleaned:
        return False
    upper = cleaned.upper()
    if upper in {"AURA-TRAINING-V1", "AURA TRAINING V1"}:
        return True
    if cleaned.startswith("-"):
        return True
    if ":" not in cleaned:
        return False
    label = cleaned.split(":", 1)[0]
    label_key = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode("ascii").strip().upper()
    if normalize_training_block_type(label_key) in PLAN_BLOCK_TYPES:
        return True
    return label_key in {
        "ALUMNO",
        "USUARIO",
        "PLAN",
        "BLOQUE",
        "TITULO",
        "SEMANA",
        "WEEK",
        "OBJETIVO",
        "OBJETIVO DEL BLOQUE",
        "DIA",
        "DAY",
        "DESCANSO",
        "REST",
        "INDICACIONES",
        "INDICACIONES GENERALES",
        "NOTAS GENERALES",
        "EJERCICIO",
        "EXERCISE",
    }


def compact_training_document_lines(text: str) -> list[str]:
    logical_lines: list[str] = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.fullmatch(r"P[aá]gina\s+\d+", line, flags=re.IGNORECASE):
            continue
        if line.upper().startswith("AURA CALISTENIA - AURA-TRAINING-V1"):
            continue
        if is_training_document_control_line(line) or not logical_lines:
            logical_lines.append(line)
        else:
            logical_lines[-1] = f"{logical_lines[-1]} {line}".strip()
    return logical_lines


def parse_training_document_text(text: str) -> tuple[str, dict]:
    username = ""
    plan_title = "Plan importado"
    weeks: list[dict] = []
    current_week: dict | None = None
    current_day: dict | None = None
    current_block: dict | None = None
    pending_indications: list[str] = []

    def ensure_week(title: str = "") -> dict:
        nonlocal current_week
        if current_week is None:
            current_week = {"title": title or f"Semana {len(weeks) + 1}", "summary": "", "days": []}
            weeks.append(current_week)
        return current_week

    def ensure_day(title: str = "") -> dict:
        nonlocal current_day, current_block
        week = ensure_week()
        if current_day is None:
            current_day = {"title": title or f"Día {len(week['days']) + 1}", "rest": False, "items": [], "status": "", "status_note": "", "feedback": ""}
            week["days"].append(current_day)
            current_block = None
        return current_day

    for raw_line in compact_training_document_lines(text):
        line = raw_line.strip()
        if not line:
            continue
        upper = line.upper()
        if upper in {"AURA-TRAINING-V1", "AURA TRAINING V1"}:
            continue
        if ":" in line:
            label, raw_value = line.split(":", 1)
            label_key = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode("ascii").strip().upper()
            value = raw_value.strip()
        else:
            label_key = ""
            value = line

        if label_key in {"ALUMNO", "USUARIO"}:
            username = value
            continue
        if label_key in {"PLAN", "BLOQUE", "TITULO"}:
            plan_title = value or plan_title
            continue
        if label_key in {"SEMANA", "WEEK"}:
            parts = split_structured_fields(value)
            title = " | ".join([part for part in parts if part]).strip()
            week_number = len(weeks) + 1
            if parts and parts[0].isdigit():
                week_number = int(parts[0])
                title = parts[1] if len(parts) > 1 and parts[1] else f"Semana {parts[0]}"
            current_week = {"number": week_number, "title": title or f"Semana {week_number}", "summary": "", "days": []}
            weeks.append(current_week)
            current_day = None
            current_block = None
            continue
        if label_key in {"OBJETIVO", "OBJETIVO DEL BLOQUE"}:
            ensure_week()["summary"] = value
            continue
        if label_key in {"DIA", "DÍA", "DAY"}:
            week = ensure_week()
            parts = split_structured_fields(value)
            title = " | ".join([part for part in parts if part]).strip()
            if parts and parts[0].isdigit():
                title = parts[1] if len(parts) > 1 and parts[1] else f"Día {parts[0]}"
            current_day = {"title": title or f"Día {len(week['days']) + 1}", "rest": False, "items": [], "status": "", "status_note": "", "feedback": ""}
            week["days"].append(current_day)
            current_block = None
            continue
        if label_key in {"DESCANSO", "REST"} and current_day is None:
            day = ensure_day(value or "Descanso")
            day["rest"] = True
            day["items"] = []
            continue
        if label_key in {"INDICACIONES", "INDICACIONES GENERALES", "NOTAS GENERALES"}:
            pending_indications.append(value)
            continue

        block_type = normalize_training_block_type(label_key)
        if block_type in PLAN_BLOCK_TYPES:
            parts = split_structured_fields(value)
            name = parts[0] if parts else ""
            if block_type == "emom":
                block = {
                    "type": "emom",
                    "name": name or "EMOM",
                    "duration": parts[1] if len(parts) > 1 else "",
                    "interval": parts[2] if len(parts) > 2 else "",
                    "rest_after": parts[3] if len(parts) > 3 else "",
                    "notes": parts[4] if len(parts) > 4 else "",
                    "exercises": [],
                }
            elif block_type == "unbroken":
                block = {
                    "type": "unbroken",
                    "name": name or "Set unbroken",
                    "rounds": parts[1] if len(parts) > 1 else "",
                    "rest_between": parts[2] if len(parts) > 2 else "",
                    "rest_after": parts[3] if len(parts) > 3 else "",
                    "notes": parts[4] if len(parts) > 4 else "",
                    "exercises": [],
                }
            else:
                block = {
                    "type": "superset",
                    "name": name or "Superserie",
                    "rounds": parts[1] if len(parts) > 1 else "",
                    "rest_between": parts[2] if len(parts) > 2 else "",
                    "rest_after": parts[3] if len(parts) > 3 else "",
                    "notes": parts[4] if len(parts) > 4 else "",
                    "exercises": [],
                }
            ensure_day()["items"].append(block)
            current_block = block
            continue

        is_child = line.startswith("-")
        if is_child:
            value = line[1:].strip()
            if value.upper().startswith("EJERCICIO:"):
                value = value.split(":", 1)[1].strip()
        elif label_key in {"EJERCICIO", "EXERCISE"}:
            pass
        else:
            pending_indications.append(line)
            continue

        item = make_plan_item_from_parts(split_structured_fields(value))
        if not item.get("exercise"):
            continue
        if is_child and current_block is not None:
            current_block.setdefault("exercises", []).append(item)
        else:
            ensure_day()["items"].append(item)
            current_block = None

    if pending_indications:
        week = ensure_week()
        current_summary = str(week.get("summary", "")).strip()
        extra = "\n".join(pending_indications).strip()
        week["summary"] = f"{current_summary}\n{extra}".strip() if current_summary else extra

    if not weeks:
        raise ValueError("No se encontraron semanas en el documento.")
    cleaned_weeks = []
    for index, week in enumerate(weeks, start=1):
        days = week.get("days") if isinstance(week, dict) else []
        if not isinstance(days, list):
            days = []
        cleaned_days = [normalize_plan_day(day) for day in days]
        while len(cleaned_days) < 7:
            cleaned_days.append(normalize_plan_day({"title": f"Día {len(cleaned_days) + 1}", "items": []}))
        cleaned_weeks.append(
            {
                "title": str(week.get("title", "")).strip() or f"Semana {index}",
                "number": int(week.get("number", index) or index),
                "summary": str(week.get("summary", "")).strip(),
                "days": cleaned_days,
            }
        )
    return username.strip(), {"title": plan_title, "weeks": cleaned_weeks}


def plan_day_has_content(day: dict) -> bool:
    if not isinstance(day, dict):
        return False
    if str(day.get("title", "")).strip() or bool(day.get("rest")):
        return True
    items = day.get("items")
    if not isinstance(items, list):
        return False
    return any(
        isinstance(item, dict)
        and (str(item.get("exercise", "")).strip() or normalize_training_block_type(item.get("type", "")) in PLAN_BLOCK_TYPES)
        for item in items
    )


def plan_week_has_content(week: dict) -> bool:
    if not isinstance(week, dict):
        return False
    if is_legacy_default_week(week):
        return False
    if str(week.get("title", "")).strip() or str(week.get("summary", "")).strip():
        return True
    days = week.get("days")
    if not isinstance(days, list):
        return False
    return any(plan_day_has_content(day) for day in days)


def merge_imported_plan(current_plan: dict, imported_plan: dict) -> dict:
    merged_plan = normalize_plan(current_plan)
    imported_weeks = imported_plan.get("weeks", []) if isinstance(imported_plan, dict) else []
    if not isinstance(imported_weeks, list):
        imported_weeks = []
    merged_weeks = merged_plan.setdefault("weeks", [])
    for imported_week in imported_weeks:
        if not isinstance(imported_week, dict):
            continue
        target_index = None
        imported_number = parse_positive_number(str(imported_week.get("number", "")))
        if imported_number and imported_number <= len(merged_weeks):
            candidate_index = imported_number - 1
            if not plan_week_has_content(merged_weeks[candidate_index]):
                target_index = candidate_index
        if target_index is None:
            for index, week in enumerate(merged_weeks):
                if not plan_week_has_content(week):
                    target_index = index
                    break
        if target_index is None:
            merged_weeks.append(imported_week)
        else:
            merged_weeks[target_index] = imported_week
    imported_title = str(imported_plan.get("title", "") if isinstance(imported_plan, dict) else "").strip()
    if imported_title:
        merged_plan["title"] = imported_title
    return normalize_plan(merged_plan)


def extract_pdf_text(upload: UploadedFile) -> str:
    if PdfReader is None:
        raise RuntimeError("pypdf no está instalado.")
    upload.file.seek(0)
    reader = PdfReader(upload.file)
    lines = []
    for page in reader.pages:
        lines.append(page.extract_text() or "")
    return "\n".join(lines).strip()


def parse_training_upload(upload: UploadedFile) -> tuple[str, dict]:
    suffix = Path(upload.filename or "").suffix.lower()
    if suffix in {".xlsx", ".csv"}:
        return parse_training_spreadsheet(upload)
    if suffix == ".pdf":
        text = extract_pdf_text(upload)
        return parse_training_document_text(text)
    raise ValueError("Formato no soportado.")


def detect_csv_delimiter(sample: str) -> str:
    candidates = [",", ";", "\t"]
    counts = {delimiter: sample.count(delimiter) for delimiter in candidates}
    return max(counts, key=counts.get) if any(counts.values()) else ","


def normalized_header_key(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", str(value or ""))
    ascii_value = normalized.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "", ascii_value)


def find_csv_column(headers: list[str], candidates: list[str]) -> str | None:
    normalized = {header: normalized_header_key(header) for header in headers}
    candidate_keys = [normalized_header_key(candidate) for candidate in candidates]
    for header, key in normalized.items():
        if key in candidate_keys:
            return header
    for header, key in normalized.items():
        if any(candidate and candidate in key for candidate in candidate_keys):
            return header
    return None


def parse_harbiz_csv(upload: UploadedFile) -> list[dict]:
    upload.file.seek(0)
    raw = upload.file.read().decode("utf-8-sig", errors="replace")
    delimiter = detect_csv_delimiter(raw[:4096])
    reader = csv.DictReader(raw.splitlines(), delimiter=delimiter)
    headers = reader.fieldnames or []
    if not headers:
        raise ValueError("El CSV no tiene cabecera.")
    full_name_col = find_csv_column(headers, ["nombre completo", "full name", "client name", "cliente", "name", "nombre"])
    first_name_col = find_csv_column(headers, ["first name", "firstname", "nombre"])
    last_name_col = find_csv_column(headers, ["last name", "lastname", "apellidos", "apellido"])
    email_col = find_csv_column(headers, ["email", "correo", "correo electronico", "e-mail", "mail"])
    phone_col = find_csv_column(headers, ["telefono", "teléfono", "movil", "móvil", "phone", "mobile", "phone number"])
    username_col = find_csv_column(headers, ["usuario", "username", "user"])
    notes_col = find_csv_column(headers, ["notas", "observaciones", "notes", "lesiones", "objetivos"])
    rows = []
    for source in reader:
        full_name = str(source.get(full_name_col or "", "") or "").strip()
        first_name = str(source.get(first_name_col or "", "") or "").strip()
        last_name = str(source.get(last_name_col or "", "") or "").strip()
        name = full_name or " ".join(part for part in [first_name, last_name] if part).strip()
        email = str(source.get(email_col or "", "") or "").strip()
        username = str(source.get(username_col or "", "") or "").strip()
        phone = str(source.get(phone_col or "", "") or "").strip()
        notes = str(source.get(notes_col or "", "") or "").strip()
        if not any([name, email, username]):
            continue
        rows.append({"name": name, "email": email, "username": username, "phone": phone, "notes": notes})
    return rows


def unique_application_username(applications: list[dict], base: str) -> str:
    existing = {str(app.get("username", "")).strip().lower() for app in applications}
    root = slugify_username(base)
    candidate = root
    suffix = 2
    while candidate.lower() in existing:
        candidate = f"{root}.{suffix}"
        suffix += 1
    existing.add(candidate.lower())
    return candidate


def parse_plan_items_from_form(data: dict[str, str], week_index: int, day_index: int) -> list[dict]:
    item_pattern = re.compile(
        rf"week{week_index}_day{day_index}_item(\d+)_(type|exercise|sets|reps|weight|rest|notes|name|rounds|duration|interval|rest_between|rest_after)$"
    )
    sub_item_pattern = re.compile(
        rf"week{week_index}_day{day_index}_item(\d+)_sub(\d+)_(exercise|sets|reps|weight|rest|notes)$"
    )
    items_by_index: dict[int, dict[str, str]] = {}
    sub_items_by_index: dict[int, dict[int, dict[str, str]]] = {}
    for key, value in data.items():
        item_match = item_pattern.match(key)
        if item_match:
            idx = int(item_match.group(1))
            field = item_match.group(2)
            items_by_index.setdefault(idx, {})[field] = str(value).strip()
            continue
        sub_match = sub_item_pattern.match(key)
        if sub_match:
            item_idx = int(sub_match.group(1))
            sub_idx = int(sub_match.group(2))
            field = sub_match.group(3)
            sub_items_by_index.setdefault(item_idx, {}).setdefault(sub_idx, {})[field] = str(value).strip()

    items = []
    for idx in sorted(items_by_index):
        item = items_by_index[idx]
        item_type = normalize_training_block_type(item.get("type", ""))
        if item_type in PLAN_BLOCK_TYPES:
            default_name = "EMOM" if item_type == "emom" else ("Set unbroken" if item_type == "unbroken" else "Superserie")
            exercises = []
            for sub_idx in sorted(sub_items_by_index.get(idx, {})):
                sub_item = sub_items_by_index[idx][sub_idx]
                exercise = sub_item.get("exercise", "").strip()
                if not exercise:
                    continue
                exercises.append(
                    {
                        "exercise": exercise,
                        "sets": sub_item.get("sets", "").strip(),
                        "reps": sub_item.get("reps", "").strip(),
                        "weight": sub_item.get("weight", "").strip(),
                        "rest": sub_item.get("rest", "").strip(),
                        "notes": sub_item.get("notes", "").strip(),
                    }
                )
            if not exercises and not item.get("name", "").strip():
                continue
            items.append(
                {
                    "type": item_type,
                    "name": item.get("name", "").strip() or default_name,
                    "rounds": item.get("rounds", "").strip(),
                    "duration": item.get("duration", "").strip(),
                    "interval": item.get("interval", "").strip(),
                    "rest_between": item.get("rest_between", "").strip(),
                    "rest_after": item.get("rest_after", "").strip(),
                    "notes": item.get("notes", "").strip(),
                    "exercises": exercises,
                }
            )
            continue

        exercise = item.get("exercise", "").strip()
        if not exercise:
            continue
        items.append(
            {
                "exercise": exercise,
                "sets": item.get("sets", "").strip(),
                "reps": item.get("reps", "").strip(),
                "weight": item.get("weight", "").strip(),
                "rest": item.get("rest", "").strip(),
                "notes": item.get("notes", "").strip(),
            }
        )
    return items


def copy_item_progress_fields(target: dict, source: dict) -> None:
    for field in ("status", "status_note", "student_note"):
        if field in source:
            target[field] = str(source.get(field, "")).strip()


def preserve_item_progress(parsed_item: dict, old_item: dict) -> None:
    parsed_type = normalize_training_block_type(parsed_item.get("type", ""))
    old_type = normalize_training_block_type(old_item.get("type", ""))
    if parsed_type in PLAN_BLOCK_TYPES and old_type in PLAN_BLOCK_TYPES:
        parsed_exercises = parsed_item.get("exercises")
        old_exercises = old_item.get("exercises")
        if not isinstance(parsed_exercises, list) or not isinstance(old_exercises, list):
            return
        for pos, parsed_sub_item in enumerate(parsed_exercises):
            if pos >= len(old_exercises):
                continue
            old_sub_item = old_exercises[pos]
            if isinstance(parsed_sub_item, dict) and isinstance(old_sub_item, dict):
                copy_item_progress_fields(parsed_sub_item, old_sub_item)
        return
    if parsed_type not in PLAN_BLOCK_TYPES and old_type not in PLAN_BLOCK_TYPES:
        copy_item_progress_fields(parsed_item, old_item)


def send_email(
    smtp_settings: dict,
    to_email: str,
    subject: str,
    body: str,
    html_body: str | None = None,
    reply_to: str | None = None,
) -> None:
    msg = EmailMessage()
    from_name = smtp_settings.get("from_name") or "AuraCalistenia"
    from_email = smtp_settings.get("username") or smtp_settings.get("admin_email") or ""
    msg["From"] = f"{from_name} <{from_email}>" if from_email else from_name
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    if reply_to:
        msg["Reply-To"] = reply_to

    host = str(smtp_settings.get("host", "")).strip()
    if not host:
        raise ValueError("SMTP host vacío.")
    try:
        port = int(smtp_settings.get("port", 587))
    except (TypeError, ValueError):
        port = 587
    username = str(smtp_settings.get("username", "")).strip()
    password = str(smtp_settings.get("password", "")).strip()
    use_tls = bool(smtp_settings.get("use_tls", True))
    use_ssl = bool(smtp_settings.get("use_ssl", False))
    if port == 465:
        use_ssl = True
        use_tls = False
    elif port == 587 and use_ssl:
        use_ssl = False
        use_tls = True
    if not use_ssl and not use_tls and host.lower() == "smtp.gmail.com":
        use_tls = True

    attempts: list[tuple[int, bool, bool]] = []
    seen_attempts: set[tuple[int, bool, bool]] = set()

    def add_attempt(attempt_port: int, attempt_ssl: bool, attempt_tls: bool) -> None:
        key = (attempt_port, bool(attempt_ssl), bool(attempt_tls))
        if key in seen_attempts:
            return
        seen_attempts.add(key)
        attempts.append(key)

    add_attempt(port, use_ssl, use_tls)
    if port == 587:
        add_attempt(465, True, False)
    elif port == 465:
        add_attempt(587, False, True)
    else:
        add_attempt(587, False, True)
        add_attempt(465, True, False)

    if host.lower() == "smtp.gmail.com":
        add_attempt(587, False, True)
        add_attempt(465, True, False)

    last_error: Exception | None = None
    last_attempt = (port, use_ssl, use_tls)
    for attempt_port, attempt_ssl, attempt_tls in attempts:
        try:
            last_attempt = (attempt_port, attempt_ssl, attempt_tls)
            if attempt_ssl:
                with smtplib.SMTP_SSL(host, attempt_port, timeout=10) as server:
                    server.ehlo()
                    if username and password:
                        server.login(username, password)
                    server.send_message(msg)
                return
            with smtplib.SMTP(host, attempt_port, timeout=10) as server:
                server.ehlo()
                if attempt_tls:
                    server.starttls()
                    server.ehlo()
                if username and password:
                    server.login(username, password)
                server.send_message(msg)
            return
        except Exception as exc:
            last_error = exc
            continue
    if last_error is None:
        raise RuntimeError("No se pudo iniciar ningún intento SMTP.")
    attempt_port, attempt_ssl, attempt_tls = last_attempt
    mode = "SSL" if attempt_ssl else ("STARTTLS" if attempt_tls else "PLAIN")
    raise RuntimeError(
        f"SMTP falló en {host}:{attempt_port} ({mode}): {type(last_error).__name__}: {last_error}"
    ) from last_error


def notify_application(
    application: dict,
    smtp_settings: dict,
    public_base_url: str = "",
) -> tuple[bool, str]:
    if smtp_missing_fields(smtp_settings):
        return False, "smtp_incomplete"
    if not smtp_settings.get("enabled"):
        return False, "smtp_disabled"

    admin_email = smtp_settings.get("admin_email") or smtp_settings.get("username")
    if not admin_email:
        return False, "smtp_incomplete"

    username = str(application.get("username", "")).strip()
    email_value = str(application.get("email", "")).strip()
    reply_to_email = email_value if is_valid_email(email_value) else None
    skill = str(application.get("skill", "")).strip()
    level = str(application.get("level", "")).strip()
    goal = str(application.get("goal", "")).strip()
    concerns = str(application.get("concerns", "")).strip()
    created_text = format_date(application.get("created_at", 0)) or "Sin fecha"
    review_token = create_application_review_token(str(application.get("id", "")).strip())
    approve_url = ""
    reject_url = ""
    expiry_text = ""
    if review_token and public_base_url:
        base_url = public_base_url.rstrip("/")
        encoded_token = urllib.parse.quote(review_token, safe="")
        approve_url = f"{base_url}/admin/applications/review?token={encoded_token}&decision=approve"
        reject_url = f"{base_url}/admin/applications/review?token={encoded_token}&decision=reject"
        expiry_text = format_date(int(time.time()) + APPLICATION_REVIEW_TOKEN_TTL) or ""

    admin_subject = f"solicitud de alta - {username}"
    admin_body = (
        "Nueva solicitud de alta registrada\n\n"
        f"Fecha: {created_text}\n"
        f"Nombre de usuario: {username}\n"
        f"Correo: {email_value}\n"
        f"Skill objetivo: {skill or 'No indicado'}\n"
        f"Nivel actual: {level or 'No indicado'}\n"
        f"Objetivo principal: {goal or 'No indicado'}\n"
        f"Inquietudes: {concerns or 'No indicó inquietudes'}\n\n"
        "Puedes responder directamente a este mensaje para contestar al alumno."
    )
    if approve_url and reject_url:
        admin_body += (
            "\n\nAcciones rápidas desde correo (con confirmación):\n"
            f"Aceptar: {approve_url}\n"
            f"Rechazar: {reject_url}\n"
        )
        if expiry_text:
            admin_body += f"Válido hasta: {expiry_text}\n"
    admin_html = "\n".join(
        [
            "<html><body style=\"font-family:Arial,sans-serif;background:#f5f7fb;color:#1e2330;\">",
            "<div style=\"max-width:680px;margin:24px auto;background:#ffffff;border:1px solid #e4e8f0;border-radius:14px;padding:24px;\">",
            "<h2 style=\"margin:0 0 14px 0;color:#b08b4a;\">Nueva solicitud de alta</h2>",
            "<p style=\"margin:0 0 16px 0;color:#5f677a;\">Se ha recibido una nueva solicitud desde la web.</p>",
            "<table style=\"width:100%;border-collapse:collapse;\">",
            f"<tr><td style=\"padding:10px;border-bottom:1px solid #edf1f7;\"><strong>Fecha</strong></td><td style=\"padding:10px;border-bottom:1px solid #edf1f7;\">{html.escape(created_text)}</td></tr>",
            f"<tr><td style=\"padding:10px;border-bottom:1px solid #edf1f7;\"><strong>Usuario</strong></td><td style=\"padding:10px;border-bottom:1px solid #edf1f7;\">{html.escape(username)}</td></tr>",
            f"<tr><td style=\"padding:10px;border-bottom:1px solid #edf1f7;\"><strong>Email</strong></td><td style=\"padding:10px;border-bottom:1px solid #edf1f7;\">{html.escape(email_value)}</td></tr>",
            f"<tr><td style=\"padding:10px;border-bottom:1px solid #edf1f7;\"><strong>Skill</strong></td><td style=\"padding:10px;border-bottom:1px solid #edf1f7;\">{html.escape(skill or 'No indicado')}</td></tr>",
            f"<tr><td style=\"padding:10px;border-bottom:1px solid #edf1f7;\"><strong>Nivel actual</strong></td><td style=\"padding:10px;border-bottom:1px solid #edf1f7;\">{html.escape(level or 'No indicado')}</td></tr>",
            f"<tr><td style=\"padding:10px;border-bottom:1px solid #edf1f7;\"><strong>Objetivo</strong></td><td style=\"padding:10px;border-bottom:1px solid #edf1f7;\">{html.escape(goal or 'No indicado')}</td></tr>",
            f"<tr><td style=\"padding:10px;vertical-align:top;\"><strong>Inquietudes</strong></td><td style=\"padding:10px;\">{html.escape(concerns or 'No indicó inquietudes')}</td></tr>",
            "</table>",
            "<p style=\"margin:16px 0 0 0;color:#5f677a;\">Puedes responder directamente a este correo para contestar al alumno.</p>",
            (
                "<div style=\"margin-top:18px;padding:14px;border:1px solid #e4e8f0;border-radius:12px;background:#fafbff;\">"
                "<p style=\"margin:0 0 10px 0;color:#394056;\"><strong>Acciones rápidas</strong></p>"
                f"<p style=\"margin:0 0 10px 0;\"><a href=\"{html.escape(approve_url)}\" style=\"display:inline-block;padding:10px 14px;background:#0d7e57;color:#fff;text-decoration:none;border-radius:10px;\">Aceptar solicitud</a></p>"
                f"<p style=\"margin:0 0 8px 0;\"><a href=\"{html.escape(reject_url)}\" style=\"display:inline-block;padding:10px 14px;background:#b35a3f;color:#fff;text-decoration:none;border-radius:10px;\">Rechazar solicitud</a></p>"
                f"<p style=\"margin:0;color:#697089;font-size:12px;\">{html.escape(f'Se pedirá confirmación final. Enlace válido hasta {expiry_text}.' if expiry_text else 'Se pedirá confirmación final.')}</p>"
                "</div>"
            )
            if approve_url and reject_url
            else "",
            "</div></body></html>",
        ]
    )

    try:
        send_email(
            smtp_settings,
            admin_email,
            admin_subject,
            admin_body,
            html_body=admin_html,
            reply_to=reply_to_email,
        )
        clear_smtp_error()
    except Exception as exc:
        remember_smtp_error(exc)
        return False, "smtp_failed"

    return True, "ok"


def notify_application_decision(
    application: dict,
    decision: str,
    smtp_settings: dict,
    public_base_url: str = "",
) -> tuple[bool, str]:
    if smtp_missing_fields(smtp_settings):
        return False, "smtp_incomplete"
    if not smtp_settings.get("enabled"):
        return False, "smtp_disabled"

    email_value = str(application.get("email", "")).strip()
    if not is_valid_email(email_value):
        return False, "invalid_email"
    username = str(application.get("username", "")).strip() or "alumno"
    base_url = str(public_base_url or "").strip().rstrip("/")
    portal_url = f"{base_url}/portal" if base_url else "/portal"
    portal_url_safe = html.escape(portal_url)

    if decision == "approved":
        subject = "Solicitud aceptada - acceso al portal Aura Calistenia"
        body = (
            f"Hola {username},\n\n"
            "Tu solicitud ha sido aceptada. Bienvenido a Aura Calistenia.\n\n"
            "ACCESO AL PORTAL\n"
            f"- URL: {portal_url}\n"
            f"- Usuario: {username}\n"
            "- Contraseña: la que creaste al registrarte\n\n"
            "GUÍA RÁPIDA DEL PORTAL\n"
            "1) Plan activo\n"
            "   Verás tu skill, objetivo y nivel actual.\n"
            "2) Plan de entrenamiento\n"
            "   Se organiza por semanas y días, con ejercicios, series, repeticiones y notas.\n"
            "3) Estado de cada ejercicio\n"
            "   Marca Hecho o Fallé y guarda motivo/sensaciones para seguimiento.\n"
            "4) Resumen semanal\n"
            "   Escribe cómo te fue en la semana y guarda el resumen.\n"
            "5) Chat con tu profesor\n"
            "   Usa el chat para dudas, ajustes técnicos y feedback.\n\n"
            "PRIMEROS PASOS RECOMENDADOS\n"
            "- Entra en la semana indicada y abre tu primer día.\n"
            "- Completa entreno y registra notas.\n"
            "- Si necesitas cambios, escribe por chat.\n\n"
            "Si no recuerdas la contraseña, entra al portal y usa la opción de recuperar acceso.\n\n"
            "Un saludo,\nAura Calistenia"
        )
        html_body = "\n".join(
            [
                "<html><body style=\"font-family:Arial,sans-serif;background:#f5f7fb;color:#1e2330;\">",
                "<div style=\"max-width:640px;margin:24px auto;background:#ffffff;border:1px solid #e4e8f0;border-radius:14px;padding:24px;\">",
                "<h2 style=\"margin:0 0 12px 0;color:#0d7e57;\">Solicitud aceptada</h2>",
                f"<p style=\"margin:0 0 10px 0;\">Hola <strong>{html.escape(username)}</strong>,</p>",
                "<p style=\"margin:0 0 12px 0;color:#2f3748;\">Tu solicitud ha sido <strong>aceptada</strong>. Ya puedes entrar al portal.</p>",
                f"<p style=\"margin:0 0 16px 0;\"><a href=\"{portal_url_safe}\" style=\"display:inline-block;padding:10px 14px;background:#0d7e57;color:#fff;text-decoration:none;border-radius:10px;font-weight:700;\">Entrar al portal</a></p>",
                "<div style=\"padding:14px;border:1px solid #e4e8f0;border-radius:12px;background:#fafbff;margin-bottom:14px;\">",
                "<p style=\"margin:0 0 8px 0;color:#394056;\"><strong>Datos de acceso</strong></p>",
                f"<p style=\"margin:0 0 6px 0;color:#5f677a;\">URL: <a href=\"{portal_url_safe}\">{portal_url_safe}</a></p>",
                f"<p style=\"margin:0 0 6px 0;color:#5f677a;\">Usuario: <strong>{html.escape(username)}</strong></p>",
                "<p style=\"margin:0;color:#5f677a;\">Contraseña: la que creaste al registrarte</p>",
                "</div>",
                "<div style=\"padding:14px;border:1px solid #e4e8f0;border-radius:12px;background:#ffffff;\">",
                "<p style=\"margin:0 0 8px 0;color:#394056;\"><strong>Qué encontrarás dentro</strong></p>",
                "<ol style=\"margin:0 0 0 18px;padding:0;color:#49506a;\">",
                "<li style=\"margin-bottom:6px;\"><strong>Plan activo:</strong> skill, objetivo y nivel actual.</li>",
                "<li style=\"margin-bottom:6px;\"><strong>Plan de entrenamiento:</strong> semanas y días con ejercicios y detalles.</li>",
                "<li style=\"margin-bottom:6px;\"><strong>Estado de ejercicios:</strong> marca Hecho/Fallé y guarda notas.</li>",
                "<li style=\"margin-bottom:6px;\"><strong>Resumen semanal:</strong> deja balance de la semana.</li>",
                "<li><strong>Chat con tu profesor:</strong> dudas, ajustes y feedback.</li>",
                "</ol>",
                "</div>",
                "<p style=\"margin:14px 0 0 0;color:#5f677a;\">Si olvidaste la contraseña, usa la opción de recuperación desde el propio portal.</p>",
                "</div></body></html>",
            ]
        )
    else:
        subject = "Estado de tu solicitud - Aura Calistenia"
        body = (
            f"Hola {username},\n\n"
            "Hemos revisado tu solicitud, pero en este momento no podemos aceptarla.\n\n"
            "Lo sentimos: ahora mismo no hay plazas disponibles. Tu solicitud se conservará "
            "para volver a estudiarla más adelante.\n\n"
            "Gracias por tu interés y comprensión.\n\n"
            "Un saludo,\nAura Calistenia"
        )
        html_body = "\n".join(
            [
                "<html><body style=\"font-family:Arial,sans-serif;background:#f5f7fb;color:#1e2330;\">",
                "<div style=\"max-width:640px;margin:24px auto;background:#ffffff;border:1px solid #e4e8f0;border-radius:14px;padding:24px;\">",
                "<h2 style=\"margin:0 0 12px 0;color:#b35a3f;\">Solicitud no aceptada por ahora</h2>",
                f"<p style=\"margin:0 0 10px 0;\">Hola <strong>{html.escape(username)}</strong>,</p>",
                "<p style=\"margin:0 0 12px 0;color:#2f3748;\">Hemos revisado tu solicitud, pero en este momento no podemos aceptarla.</p>",
                "<p style=\"margin:0 0 12px 0;color:#5f677a;\">Lo sentimos: ahora mismo no hay plazas disponibles. Tu solicitud se conservará para volver a estudiarla más adelante.</p>",
                "<p style=\"margin:0;color:#5f677a;\">Gracias por tu interés y comprensión.</p>",
                "</div></body></html>",
            ]
        )

    try:
        send_email(smtp_settings, email_value, subject, body, html_body=html_body)
        clear_smtp_error()
    except Exception as exc:
        remember_smtp_error(exc)
        return False, "smtp_failed"
    return True, "ok"


def notify_application_decision_async(
    application: dict,
    decision: str,
    smtp_settings: dict | None = None,
    public_base_url: str = "",
) -> bool:
    settings = normalize_smtp_settings(smtp_settings) if isinstance(smtp_settings, dict) else load_smtp_settings()
    if smtp_missing_fields(settings):
        return False
    if not settings.get("enabled"):
        return False

    payload = clone_json_data(application if isinstance(application, dict) else {})
    settings_payload = clone_json_data(settings)
    base_url = str(public_base_url or "").strip()

    def worker() -> None:
        notify_application_decision(
            payload,
            decision,
            settings_payload,
            public_base_url=base_url,
        )

    run_background_task(worker)
    return True


def notify_password_reset(username: str, email_value: str, reset_url: str, smtp_settings: dict) -> tuple[bool, str]:
    if smtp_missing_fields(smtp_settings):
        return False, "smtp_incomplete"
    if not smtp_settings.get("enabled"):
        return False, "smtp_disabled"

    subject = "Restablecer contraseña - AuraCalistenia"
    ttl_minutes = max(int(RESET_TOKEN_TTL / 60), 1)
    body = (
        "Has solicitado restablecer tu contraseña.\n\n"
        f"Usuario: {username}\n"
        f"Enlace de restablecimiento: {reset_url}\n\n"
        f"Este enlace caduca en {ttl_minutes} minutos."
    )
    html_body = "\n".join(
        [
            "<html><body style=\"font-family:Arial,sans-serif;background:#f5f7fb;color:#1e2330;\">",
            "<div style=\"max-width:640px;margin:24px auto;background:#ffffff;border:1px solid #e4e8f0;border-radius:14px;padding:24px;\">",
            "<h2 style=\"margin:0 0 12px 0;color:#b08b4a;\">Restablecer contraseña</h2>",
            f"<p style=\"margin:0 0 8px 0;\">Hola <strong>{html.escape(username)}</strong>,</p>",
            "<p style=\"margin:0 0 14px 0;color:#5f677a;\">Pulsa en el botón para crear una contraseña nueva.</p>",
            f"<p style=\"margin:0 0 14px 0;\"><a href=\"{html.escape(reset_url)}\" style=\"display:inline-block;padding:12px 18px;background:#0d7e57;color:#fff;text-decoration:none;border-radius:10px;\">Restablecer contraseña</a></p>",
            f"<p style=\"margin:0;color:#5f677a;\">Este enlace caduca en {ttl_minutes} minutos. Si no lo solicitaste, ignora este correo.</p>",
            "</div></body></html>",
        ]
    )
    try:
        send_email(smtp_settings, email_value, subject, body, html_body=html_body)
        clear_smtp_error()
    except Exception as exc:
        remember_smtp_error(exc)
        return False, "smtp_failed"
    return True, "ok"


def notify_smtp_test(smtp_settings: dict) -> tuple[bool, str]:
    if smtp_missing_fields(smtp_settings):
        return False, "smtp_incomplete"
    if not smtp_settings.get("enabled"):
        return False, "smtp_disabled"
    target_email = str(smtp_settings.get("admin_email") or smtp_settings.get("username") or "").strip()
    if not target_email:
        return False, "smtp_incomplete"
    subject = "Prueba SMTP - AuraCalistenia"
    body = (
        "Correo de prueba enviado desde el panel admin.\n\n"
        "Si recibes este email, la configuración SMTP funciona correctamente."
    )
    try:
        send_email(smtp_settings, target_email, subject, body)
        clear_smtp_error()
    except Exception as exc:
        remember_smtp_error(exc)
        return False, "smtp_failed"
    return True, "ok"


def handle_file_upload(field: UploadedFile) -> tuple[str, str] | None:
    if not field.filename:
        return None
    original = Path(field.filename).name
    ext = Path(original).suffix.lower()
    if ext not in ALLOWED_VIDEO_EXT and ext not in ALLOWED_IMAGE_EXT:
        return None
    safe_name = f"{int(time.time())}_{secrets.token_hex(4)}{ext}"
    dest = UPLOAD_DIR / safe_name

    with dest.open("wb") as handle:
        field.file.seek(0)
        shutil.copyfileobj(field.file, handle)

    if dest.stat().st_size > MAX_UPLOAD_BYTES:
        dest.unlink(missing_ok=True)
        return None
    return safe_name, ext


def move_item_by_id(items: list[dict], item_id: str, direction: str) -> tuple[list[dict], bool]:
    index = -1
    for idx, item in enumerate(items):
        if str(item.get("id", "")).strip() == item_id:
            index = idx
            break
    if index == -1:
        return items, False
    step = -1 if direction == "up" else 1
    target = index + step
    if target < 0 or target >= len(items):
        return items, False
    reordered = list(items)
    reordered[index], reordered[target] = reordered[target], reordered[index]
    return reordered, True


class AuraHandler(SimpleHTTPRequestHandler):
    def handle_one_request(self) -> None:
        DB_REQUEST.active = True
        DB_REQUEST.connection = None
        try:
            super().handle_one_request()
        finally:
            conn = getattr(DB_REQUEST, "connection", None)
            DB_REQUEST.active = False
            DB_REQUEST.connection = None
            if conn is not None:
                conn.close()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE_DIR), **kwargs)

    def send_head(self):
        self._range_remaining = None
        path = Path(self.translate_path(self.path))
        range_header = self.headers.get("Range", "")
        if (not range_header or self.headers.get("If-Range")
                or path.suffix.lower() not in ALLOWED_VIDEO_EXT or not path.is_file()):
            return super().send_head()
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
        if not match or not any(match.groups()):
            return super().send_head()
        size = path.stat().st_size
        first, last = match.groups()
        if first:
            start = int(first)
            end = min(int(last), size - 1) if last else size - 1
        else:
            start = max(0, size - int(last))
            end = size - 1
        if start >= size or start > end:
            self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        stream = path.open("rb")
        stream.seek(start)
        self._range_remaining = end - start + 1
        self.send_response(HTTPStatus.PARTIAL_CONTENT)
        self.send_header("Content-Type", self.guess_type(str(path)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(self._range_remaining))
        self.send_header("Last-Modified", self.date_time_string(path.stat().st_mtime))
        self.end_headers()
        return stream

    def copyfile(self, source, outputfile):
        remaining = getattr(self, "_range_remaining", None)
        if remaining is None:
            return super().copyfile(source, outputfile)
        while remaining > 0:
            chunk = source.read(min(64 * 1024, remaining))
            if not chunk:
                break
            outputfile.write(chunk)
            remaining -= len(chunk)

    def end_headers(self) -> None:
        path = urllib.parse.urlparse(self.path).path.lower()
        static_ext = (
            ".css",
            ".js",
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
            ".svg",
            ".gif",
            ".mp4",
            ".webm",
            ".ogg",
            ".mov",
            ".woff",
            ".woff2",
        )
        if path.startswith("/uploads/") or path.endswith(static_ext):
            self.send_header("Cache-Control", "public, max-age=604800, immutable")
        elif path in {"/", "/admin", "/admin/", "/portal", "/portal/", "/password/reset"} or path.endswith(".html"):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def send_html(
        self,
        content: str,
        status: int = HTTPStatus.OK,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        encoded = content.encode("utf-8")
        accepted = self.headers.get("Accept-Encoding", "")
        use_gzip = any(
            item.split(";")[0].strip() == "gzip"
            and not re.search(r";\s*q=0(?:\.0*)?(?:\s|$)", item)
            for item in accepted.split(",")
        ) and len(encoded) > 1024
        if use_gzip:
            encoded = gzip.compress(encoded, compresslevel=5)
        self.send_response(status)
        self.send_header("Vary", "Accept-Encoding")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        if extra_headers:
            for header_name, header_value in extra_headers:
                self.send_header(header_name, header_value)
        self.end_headers()
        self.wfile.write(encoded)

    def send_bytes(self, payload: bytes, content_type: str, filename: str | None = None) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(payload)

    def wants_json(self) -> bool:
        requested_with = self.headers.get("X-Requested-With", "").strip().lower()
        accept = self.headers.get("Accept", "").lower()
        return requested_with == "fetch" or "application/json" in accept

    def send_json(self, payload: dict, status: int = HTTPStatus.OK) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.end_headers()

    def admin_redirect(self, status: str) -> None:
        referer = self.headers.get("Referer", "")
        if "/admin" in referer:
            try:
                parsed = urllib.parse.urlparse(referer)
                ref_query = urllib.parse.parse_qs(parsed.query)
            except Exception:
                ref_query = {}
            target_query = {"status": status}
            for key in ("admin_section", "plan_user"):
                value = str((ref_query.get(key) or [""])[0]).strip()
                if value:
                    target_query[key] = value
            self.redirect(f"/admin?{urllib.parse.urlencode(target_query)}")
        else:
            self.redirect(f"/?admin_status={status}#acceso")

    def redirect_user_access(self, status: str) -> None:
        referer = self.headers.get("Referer", "")
        target = "/portal" if "/portal" in referer else "/"
        suffix = f"?access={status}" + ("" if target == "/portal" else "#acceso")
        self.redirect(f"{target}{suffix}")

    def get_public_base_url(self) -> str:
        forwarded = self.headers.get("Forwarded", "")
        proto = self.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip()
        host = self.headers.get("X-Forwarded-Host", "").split(",", 1)[0].strip()
        if not host:
            host = self.headers.get("Host", "").split(",", 1)[0].strip()
        if not host:
            host = "localhost:8000"
        if not proto and "proto=https" in forwarded.lower():
            proto = "https"
        if proto not in {"http", "https"}:
            host_lower = host.lower()
            if host_lower.startswith("localhost") or host_lower.startswith("127.0.0.1"):
                proto = "http"
            else:
                proto = "https"
        return f"{proto}://{host}"

    def apply_user_home_grace_ttl(self, cookie_header: str | None, query: dict[str, list[str]]) -> None:
        from_portal = str((query.get("from") or [""])[0]).strip().lower() == "portal"
        referer = self.headers.get("Referer", "")
        if not from_portal and "/portal" not in referer:
            return
        token = get_cookie_token(cookie_header, USER_SESSION_COOKIE)
        if not token:
            return
        sessions = load_json(SESSIONS_PATH, {})
        if not isinstance(sessions, dict):
            return
        session_data = sessions.get(token)
        if not isinstance(session_data, dict):
            return
        if session_data.get("role") != "user":
            return
        session_data["expires"] = time.time() + USER_HOME_GRACE_TTL
        sessions[token] = session_data
        save_json(SESSIONS_PATH, sessions)

    def record_public_visit(self, cookie_header: str | None) -> list[tuple[str, str]]:
        visit_token = str(get_cookie_token(cookie_header, VISIT_COOKIE) or "").strip()
        unique_visit = not visit_token
        if unique_visit:
            visit_token = secrets.token_urlsafe(18)
        run_background_job(increment_visit_stats, unique_visit)
        if not unique_visit:
            return []
        return [
            (
                "Set-Cookie",
                f"{VISIT_COOKIE}={visit_token}; Path=/; Max-Age={VISIT_COOKIE_TTL}; HttpOnly; SameSite=Lax",
            )
        ]

    def handle_application_review(self, query: dict[str, list[str]]) -> None:
        token = (query.get("token") or [""])[0].strip()
        decision = normalize_application_decision((query.get("decision") or [""])[0])
        if not token or not decision:
            card = "\n".join(
                [
                    '<div class="admin-login glass-card">',
                    "  <h2>Enlace no válido</h2>",
                    "  <p>No se pudo identificar la acción de revisión.</p>",
                    '  <a class="btn glass primary" href="/admin">Ir al panel admin</a>',
                    "</div>",
                ]
            )
            self.send_html(render_review_page(card))
            return

        token_payload = peek_application_review_token(token)
        if not token_payload:
            card = "\n".join(
                [
                    '<div class="admin-login glass-card">',
                    "  <h2>Enlace caducado</h2>",
                    "  <p>Este enlace de revisión ya no está disponible.</p>",
                    '  <a class="btn glass primary" href="/admin">Ir al panel admin</a>',
                    "</div>",
                ]
            )
            self.send_html(render_review_page(card))
            return

        if token_payload.get("used"):
            used_decision = str(token_payload.get("used_decision", "")).strip().lower()
            used_text = "aceptada" if used_decision == "approved" else ("rechazada" if used_decision == "rejected" else "revisada")
            card = "\n".join(
                [
                    '<div class="admin-login glass-card">',
                    "  <h2>Solicitud ya revisada</h2>",
                    f"  <p>Esta solicitud ya fue <strong>{used_text}</strong> con este enlace.</p>",
                    '  <a class="btn glass primary" href="/admin">Ir al panel admin</a>',
                    "</div>",
                ]
            )
            self.send_html(render_review_page(card))
            return

        app_id = str(token_payload.get("app_id", "")).strip()
        applications = load_applications()
        target_app = None
        for app in applications:
            if str(app.get("id", "")).strip() == app_id:
                target_app = app
                break

        if not target_app:
            mark_application_review_token_used(token, decision)
            card = "\n".join(
                [
                    '<div class="admin-login glass-card">',
                    "  <h2>Solicitud no disponible</h2>",
                    "  <p>La solicitud ya no existe o fue procesada desde otro lugar.</p>",
                    '  <a class="btn glass primary" href="/admin">Ir al panel admin</a>',
                    "</div>",
                ]
            )
            self.send_html(render_review_page(card))
            return

        action_label = "aceptar" if decision == "approved" else "rechazar"
        button_label = "Confirmar aceptación" if decision == "approved" else "Confirmar rechazo"
        username = html.escape(str(target_app.get("username", "")).strip() or "alumno")
        email_value = html.escape(str(target_app.get("email", "")).strip() or "sin email")
        skill = html.escape(str(target_app.get("skill", "")).strip() or "sin skill")
        goal = html.escape(str(target_app.get("goal", "")).strip() or "sin objetivo")

        card = "\n".join(
            [
                '<div class="admin-login glass-card">',
                "  <h2>Revisión desde correo</h2>",
                f"  <p>Vas a <strong>{action_label}</strong> esta solicitud:</p>",
                "  <ul class=\"join-steps\">",
                f"    <li>Usuario: <strong>{username}</strong></li>",
                f"    <li>Email: {email_value}</li>",
                f"    <li>Skill: {skill}</li>",
                f"    <li>Objetivo: {goal}</li>",
                "  </ul>",
                '  <form class="admin-form" action="/admin/applications/review/confirm" method="post">',
                f'    <input type="hidden" name="token" value="{html.escape(token)}">',
                f'    <input type="hidden" name="decision" value="{decision}">',
                f'    <button class="btn glass primary" type="submit">{button_label}</button>',
                "  </form>",
                '  <a class="btn glass ghost small" href="/admin">Abrir panel admin</a>',
                "</div>",
            ]
        )
        self.send_html(render_review_page(card))

    def handle_application_review_confirm(self) -> None:
        data, _ = parse_post_data(self)
        token = data.get("token", "").strip()
        decision = normalize_application_decision(data.get("decision", ""))
        if not token or not decision:
            card = "\n".join(
                [
                    '<div class="admin-login glass-card">',
                    "  <h2>Enlace no válido</h2>",
                    "  <p>Faltan datos de confirmación.</p>",
                    '  <a class="btn glass primary" href="/admin">Ir al panel admin</a>',
                    "</div>",
                ]
            )
            self.send_html(render_review_page(card))
            return

        token_payload = peek_application_review_token(token)
        if not token_payload:
            card = "\n".join(
                [
                    '<div class="admin-login glass-card">',
                    "  <h2>Enlace caducado</h2>",
                    "  <p>Este enlace de revisión ya no está disponible.</p>",
                    '  <a class="btn glass primary" href="/admin">Ir al panel admin</a>',
                    "</div>",
                ]
            )
            self.send_html(render_review_page(card))
            return

        if token_payload.get("used"):
            card = "\n".join(
                [
                    '<div class="admin-login glass-card">',
                    "  <h2>Solicitud ya revisada</h2>",
                    "  <p>Esta acción ya fue confirmada anteriormente.</p>",
                    '  <a class="btn glass primary" href="/admin">Ir al panel admin</a>',
                    "</div>",
                ]
            )
            self.send_html(render_review_page(card))
            return

        app_id = str(token_payload.get("app_id", "")).strip()
        applications = load_applications()
        target_app = None
        if decision == "approved":
            for app in applications:
                if str(app.get("id", "")).strip() != app_id:
                    continue
                app["approved"] = True
                target_app = app
                break
        else:
            remaining = []
            for app in applications:
                if str(app.get("id", "")).strip() == app_id and target_app is None:
                    target_app = app
                    continue
                remaining.append(app)
            applications = remaining

        mark_application_review_token_used(token, decision)

        if not target_app:
            card = "\n".join(
                [
                    '<div class="admin-login glass-card">',
                    "  <h2>Solicitud no disponible</h2>",
                    "  <p>La solicitud ya no existe o fue procesada desde otro lugar.</p>",
                    '  <a class="btn glass primary" href="/admin">Ir al panel admin</a>',
                    "</div>",
                ]
            )
            self.send_html(render_review_page(card))
            return

        save_json(APPLICATIONS_PATH, applications)
        smtp_settings = load_smtp_settings()
        queued = notify_application_decision_async(
            target_app,
            decision,
            smtp_settings,
            public_base_url=self.get_public_base_url(),
        )
        status_text = "aceptada" if decision == "approved" else "rechazada"
        mail_text = (
            "Se enviará notificación al alumno en segundo plano."
            if queued
            else "No se pudo iniciar el envío del correo al alumno."
        )
        card = "\n".join(
            [
                '<div class="admin-login glass-card">',
                "  <h2>Solicitud procesada</h2>",
                f"  <p>La solicitud fue <strong>{status_text}</strong>.</p>",
                f"  <p>{html.escape(mail_text)}</p>",
                '  <a class="btn glass primary" href="/admin">Ir al panel admin</a>',
                "</div>",
            ]
        )
        self.send_html(render_review_page(card))

    def handle_export_json(self) -> None:
        timestamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
        memory = BytesIO()
        files = [
            ("events.json", EVENTS_PATH),
            ("videos.json", VIDEOS_PATH),
            ("applications.json", APPLICATIONS_PATH),
            ("submissions.json", SUBMISSIONS_PATH),
            ("chats.json", CHATS_PATH),
            ("sessions.json", SESSIONS_PATH),
            ("settings.json", SETTINGS_PATH),
            ("content.json", CONTENT_PATH),
            ("password_resets.json", PASSWORD_RESETS_PATH),
            ("application_review_tokens.json", APPLICATION_REVIEW_TOKENS_PATH),
        ]
        with ZipFile(memory, mode="w", compression=ZIP_DEFLATED) as bundle:
            defaults = {
                "events.json": [],
                "videos.json": [],
                "applications.json": [],
                "submissions.json": [],
                "chats.json": [],
                "sessions.json": {},
                "settings.json": {},
                "content.json": {},
                "password_resets.json": {},
                "application_review_tokens.json": {},
            }
            for archive_name, source_path in files:
                payload = load_json(source_path, defaults.get(archive_name, {}))
                bundle.writestr(
                    archive_name,
                    json.dumps(payload, indent=2, ensure_ascii=True),
                )
        payload = memory.getvalue()
        self.send_bytes(payload, "application/zip", f"aura-backup-{timestamp}.zip")

    def handle_week_comments_pdf(self, query: dict[str, list[str]]) -> None:
        if SimpleDocTemplate is None:
            self.redirect("/portal?access=comments_pdf_error")
            return
        cookie_header = self.headers.get("Cookie")
        portal_user = get_session_user(cookie_header, USER_SESSION_COOKIE, "user")
        if not portal_user:
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        try:
            week_number = int((query.get("week") or ["1"])[0])
        except ValueError:
            week_number = 1
        applications = load_applications()
        application = find_application(applications, portal_user)
        if not application:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            payload = build_week_report_pdf(application, week_number)
        except IndexError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        filename = f"informe_{slugify_username(portal_user)}_semana_{week_number}.pdf"
        self.send_bytes(payload, "application/pdf", filename)

    def handle_admin_week_report_pdf(self, query: dict[str, list[str]]) -> None:
        """Download a student's weekly report from the authenticated admin panel."""
        if SimpleDocTemplate is None:
            self.send_error(HTTPStatus.SERVICE_UNAVAILABLE)
            return
        username = (query.get("username") or [""])[0].strip()
        try:
            week_number = int((query.get("week") or ["1"])[0])
        except ValueError:
            week_number = 1
        application = find_application(load_applications(), username)
        if not application:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            payload = build_week_report_pdf(application, week_number)
        except IndexError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        filename = f"informe_{slugify_username(username)}_semana_{week_number}.pdf"
        self.send_bytes(payload, "application/pdf", filename)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        cookie_header = self.headers.get("Cookie")

        if path in {"/", "/index.html"}:
            self.apply_user_home_grace_ttl(cookie_header, query)
            page = render_index(query, cookie_header)
            visit_headers = self.record_public_visit(cookie_header)
            self.send_html(page, extra_headers=visit_headers)
            return

        if path == "/admin/applications/review":
            self.handle_application_review(query)
            return

        if path == "/admin" or path == "/admin/":
            user = get_session_user(cookie_header, ADMIN_SESSION_COOKIE, "admin")
            if user:
                self.send_html(render_admin_page(query))
            else:
                access = (query.get("access") or [""])[0]
                error = "Credenciales admin incorrectas." if access == "admin_error" else None
                self.send_html(render_login_page(error))
            return

        if path == "/admin.html":
            self.redirect("/admin")
            return

        if path == "/portal.html":
            self.redirect("/portal")
            return

        if path == "/legal":
            self.redirect("/legal.html")
            return

        if path == "/portal" or path == "/portal/":
            self.send_html(render_portal_page(query, cookie_header))
            return

        if path == "/password/reset":
            self.send_html(render_password_reset_page(query))
            return

        if path == "/admin/export/json":
            user = get_session_user(cookie_header, ADMIN_SESSION_COOKIE, "admin")
            if not user:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            self.handle_export_json()
            return

        if path == "/admin/week/report.pdf":
            user = get_session_user(cookie_header, ADMIN_SESSION_COOKIE, "admin")
            if not user:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            self.handle_admin_week_report_pdf(query)
            return

        if path == "/portal/week/comments.pdf":
            user = get_session_user(cookie_header, USER_SESSION_COOKIE, "user")
            if not user:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            self.handle_week_comments_pdf(query)
            return

        if path.startswith("/data/"):
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        super().do_GET()

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/apply":
            self.handle_apply()
            return

        if path == "/admin/login":
            self.handle_admin_login()
            return

        if path == "/admin/logout":
            self.handle_admin_logout()
            return

        if path == "/login":
            self.handle_login()
            return

        if path == "/logout":
            self.handle_user_logout()
            return

        if path == "/password/forgot":
            self.handle_password_forgot()
            return

        if path == "/password/reset":
            self.handle_password_reset()
            return

        if path == "/admin/applications/review/confirm":
            self.handle_application_review_confirm()
            return

        if path == "/user/submissions/add":
            self.handle_submission_add()
            return

        if path == "/portal/day/update":
            self.handle_day_update()
            return

        if path == "/portal/item/update":
            self.handle_item_update()
            return

        if path == "/portal/week/update":
            self.handle_week_update()
            return

        if path == "/portal/chat/send":
            self.handle_portal_chat_send()
            return

        admin_user = get_session_user(self.headers.get("Cookie"), ADMIN_SESSION_COOKIE, "admin")
        if not admin_user:
            self.send_error(HTTPStatus.FORBIDDEN)
            return

        if path == "/admin/events/add":
            self.handle_event_add()
            return

        if path == "/admin/events/update":
            self.handle_event_update()
            return

        if path == "/admin/events/move":
            self.handle_event_move()
            return

        if path == "/admin/events/delete":
            self.handle_event_delete()
            return

        if path == "/admin/videos/add":
            self.handle_video_add()
            return

        if path == "/admin/videos/update":
            self.handle_video_update()
            return

        if path == "/admin/videos/move":
            self.handle_video_move()
            return

        if path == "/admin/videos/delete":
            self.handle_video_delete()
            return

        if path == "/admin/plan/update":
            self.handle_plan_update()
            return

        if path in {"/admin/plan/import-pdf", "/admin/plan/import-file"}:
            self.handle_plan_import_file()
            return

        if path == "/admin/plan/backups/clear":
            self.handle_plan_backups_clear()
            return

        if path == "/admin/import/harbiz":
            self.handle_harbiz_import()
            return

        if path == "/admin/content":
            self.handle_content_update()
            return

        if path == "/admin/smtp/test":
            self.handle_smtp_test()
            return

        if path == "/admin/clients/add":
            self.handle_client_add()
            return

        if path == "/admin/clients/duplicate":
            self.handle_client_duplicate()
            return

        if path == "/admin/applications/approve":
            self.handle_application_approve()
            return

        if path == "/admin/applications/delete":
            self.handle_application_delete()
            return

        if path == "/admin/submissions/comment":
            self.handle_submission_comment()
            return

        if path == "/admin/submissions/delete":
            self.handle_submission_delete()
            return

        if path == "/admin/chat/send":
            self.handle_admin_chat_send()
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def handle_apply(self) -> None:
        data, _ = parse_post_data(self)
        username = data.get("username", "").strip()
        password = data.get("password", "").strip()
        email = data.get("email", "").strip()
        skill = data.get("skill", "").strip()
        level = data.get("level", "").strip()
        goal = data.get("goal", "").strip()
        concerns = data.get("concerns", "").strip()

        if not all([username, password, email, skill, goal]):
            self.redirect("/?status=error&message=Faltan campos obligatorios#registro")
            return
        if not is_valid_email(email):
            self.redirect("/?status=error&message=Email inválido#registro")
            return

        applications = load_applications()
        for app in applications:
            if app.get("username", "").lower() == username.lower():
                self.redirect("/?status=error&message=Usuario ya registrado#registro")
                return
            if app.get("email", "").lower() == email.lower():
                self.redirect("/?status=error&message=Email ya registrado#registro")
                return

        salt, pw_hash = hash_password(password)
        application = {
            "id": secrets.token_hex(6),
            "username": username,
            "email": email,
            "skill": skill,
            "level": level,
            "goal": goal,
            "concerns": concerns,
            "salt": salt,
            "hash": pw_hash,
            "approved": False,
            "plan": copy_default_plan(),
            "created_at": int(time.time()),
        }
        applications.append(application)
        save_json(APPLICATIONS_PATH, applications)

        smtp_settings = load_smtp_settings()
        missing = smtp_missing_fields(smtp_settings)
        if missing:
            detail = urllib.parse.quote(f"Faltan variables en Render: {', '.join(missing)}")
            self.redirect(f"/?status=smtp_incomplete&message={detail}#registro")
            return
        if not smtp_settings.get("enabled"):
            self.redirect("/?status=smtp_disabled#registro")
            return
        run_background_job(
            notify_application,
            clone_json_data(application),
            clone_json_data(smtp_settings),
            public_base_url=self.get_public_base_url(),
        )
        self.redirect("/?status=ok#registro")

    def handle_admin_login(self) -> None:
        data, _ = parse_post_data(self)
        username = data.get("username", "").strip()
        password = data.get("password", "").strip()
        settings = enforce_admin_credentials()
        admin = settings.get("admin", {})
        if username != admin.get("username"):
            self.redirect("/admin?access=admin_error")
            return
        if not verify_password(password, admin.get("salt", ""), admin.get("hash", "")):
            self.redirect("/admin?access=admin_error")
            return

        cookie_header = self.headers.get("Cookie")
        old_user_token = get_cookie_token(cookie_header, USER_SESSION_COOKIE)
        if old_user_token:
            delete_session(old_user_token)
        token = create_session(username, "admin")
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header(
            "Set-Cookie",
            f"{ADMIN_SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax",
        )
        self.send_header("Set-Cookie", f"{USER_SESSION_COOKIE}=deleted; Path=/; Max-Age=0")
        self.send_header("Location", "/admin")
        self.end_headers()

    def handle_admin_logout(self) -> None:
        cookie_header = self.headers.get("Cookie")
        user = get_session_user(cookie_header, ADMIN_SESSION_COOKIE, "admin")
        token = get_cookie_token(cookie_header, ADMIN_SESSION_COOKIE)
        if user and token:
            delete_session(token)
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Set-Cookie", f"{ADMIN_SESSION_COOKIE}=deleted; Path=/; Max-Age=0")
        self.send_header("Location", "/portal")
        self.end_headers()

    def handle_login(self) -> None:
        data, _ = parse_post_data(self)
        username = data.get("username", "").strip()
        password = data.get("password", "").strip()
        if not username or not password:
            referer = self.headers.get("Referer", "")
            target = "/portal" if "/portal" in referer else "/"
            suffix = "?access=user_missing" + ("" if target == "/portal" else "#acceso")
            self.redirect(f"{target}{suffix}")
            return

        settings = enforce_admin_credentials()
        admin = settings.get("admin", {})
        if username == admin.get("username"):
            if verify_password(password, admin.get("salt", ""), admin.get("hash", "")):
                cookie_header = self.headers.get("Cookie")
                old_user_token = get_cookie_token(cookie_header, USER_SESSION_COOKIE)
                if old_user_token:
                    delete_session(old_user_token)
                token = create_session(username, "admin")
                self.send_response(HTTPStatus.SEE_OTHER)
                self.send_header(
                    "Set-Cookie",
                    f"{ADMIN_SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax",
                )
                self.send_header("Set-Cookie", f"{USER_SESSION_COOKIE}=deleted; Path=/; Max-Age=0")
                self.send_header("Location", "/admin")
                self.end_headers()
                return
            self.redirect("/admin?access=admin_error")
            return

        applications = load_applications()
        app = find_application(applications, username)
        if not app:
            referer = self.headers.get("Referer", "")
            target = "/portal" if "/portal" in referer else "/"
            suffix = "?access=user_error" + ("" if target == "/portal" else "#acceso")
            self.redirect(f"{target}{suffix}")
            return
        if not verify_password(password, app.get("salt", ""), app.get("hash", "")):
            referer = self.headers.get("Referer", "")
            target = "/portal" if "/portal" in referer else "/"
            suffix = "?access=user_error" + ("" if target == "/portal" else "#acceso")
            self.redirect(f"{target}{suffix}")
            return
        if not app.get("approved"):
            referer = self.headers.get("Referer", "")
            target = "/portal" if "/portal" in referer else "/"
            suffix = "?access=user_pending" + ("" if target == "/portal" else "#acceso")
            self.redirect(f"{target}{suffix}")
            return

        cookie_header = self.headers.get("Cookie")
        old_admin_token = get_cookie_token(cookie_header, ADMIN_SESSION_COOKIE)
        if old_admin_token:
            delete_session(old_admin_token)
        token = create_session(username, "user")
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header(
            "Set-Cookie",
            f"{USER_SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax",
        )
        self.send_header("Set-Cookie", f"{ADMIN_SESSION_COOKIE}=deleted; Path=/; Max-Age=0")
        self.send_header("Location", "/portal")
        self.end_headers()

    def handle_user_logout(self) -> None:
        cookie_header = self.headers.get("Cookie")
        user = get_session_user(cookie_header, USER_SESSION_COOKIE, "user")
        token = get_cookie_token(cookie_header, USER_SESSION_COOKIE)
        if user and token:
            delete_session(token)
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Set-Cookie", f"{USER_SESSION_COOKIE}=deleted; Path=/; Max-Age=0")
        referer = self.headers.get("Referer", "")
        target = "/portal" if "/portal" in referer else "/"
        suffix = "?access=user_logout" + ("" if target == "/portal" else "#acceso")
        self.send_header("Location", f"{target}{suffix}")
        self.end_headers()

    def handle_password_forgot(self) -> None:
        data, _ = parse_post_data(self)
        username = data.get("username", "").strip()
        email_value = data.get("email", "").strip().lower()
        if not username or not email_value:
            self.redirect_user_access("user_reset_missing")
            return

        applications = load_applications()
        app = find_application(applications, username)
        if not app:
            self.redirect_user_access("user_reset_sent")
            return
        app_email = str(app.get("email", "")).strip().lower()
        if app_email != email_value:
            self.redirect_user_access("user_reset_sent")
            return

        token = create_password_reset_token(str(app.get("username", username)).strip(), app_email)
        reset_url = f"{self.get_public_base_url()}/password/reset?token={urllib.parse.quote(token)}"
        smtp_settings = load_smtp_settings()
        ok, reason = notify_password_reset(str(app.get("username", username)).strip(), app_email, reset_url, smtp_settings)
        if not ok:
            consume_password_reset_token(token)
            if reason == "smtp_disabled":
                self.redirect_user_access("user_reset_smtp_disabled")
                return
            if reason == "smtp_incomplete":
                self.redirect_user_access("user_reset_smtp_incomplete")
                return
            if reason == "smtp_failed":
                self.redirect_user_access("user_reset_smtp_failed")
                return
            self.redirect_user_access("user_reset_invalid")
            return
        self.redirect_user_access("user_reset_sent")

    def handle_password_reset(self) -> None:
        data, _ = parse_post_data(self)
        token = data.get("token", "").strip()
        password = data.get("password", "").strip()
        password_confirm = data.get("password_confirm", "").strip()
        if not token:
            self.redirect("/password/reset?access=user_reset_invalid")
            return
        if not password or password != password_confirm:
            quoted = urllib.parse.quote(token)
            self.redirect(f"/password/reset?token={quoted}&access=user_reset_mismatch")
            return

        payload = consume_password_reset_token(token)
        if not payload:
            self.redirect("/password/reset?access=user_reset_invalid")
            return

        username = str(payload.get("username", "")).strip()
        email_value = str(payload.get("email", "")).strip().lower()
        applications = load_applications()
        app = find_application(applications, username)
        if not app:
            self.redirect("/password/reset?access=user_reset_invalid")
            return
        if str(app.get("email", "")).strip().lower() != email_value:
            self.redirect("/password/reset?access=user_reset_invalid")
            return

        salt, pw_hash = hash_password(password)
        app["salt"] = salt
        app["hash"] = pw_hash
        save_json(APPLICATIONS_PATH, applications)
        self.redirect("/portal?access=user_reset_done")

    def handle_event_add(self) -> None:
        data, _ = parse_post_data(self)
        title = data.get("title", "").strip()
        date = data.get("date", "").strip()
        location = data.get("location", "").strip()
        description = data.get("description", "").strip()
        tag = data.get("tag", "").strip()
        if not all([title, date, location, description, tag]):
            self.admin_redirect("error")
            return

        events = load_json(EVENTS_PATH, [])
        events.append(
            {
                "id": f"evt_{secrets.token_hex(4)}",
                "date": date,
                "location": location,
                "title": title,
                "description": description,
                "tag": tag,
            }
        )
        save_json(EVENTS_PATH, events)
        self.admin_redirect("event_added")

    def handle_event_update(self) -> None:
        data, _ = parse_post_data(self)
        event_id = data.get("id", "").strip()
        title = data.get("title", "").strip()
        date = data.get("date", "").strip()
        location = data.get("location", "").strip()
        description = data.get("description", "").strip()
        tag = data.get("tag", "").strip()
        if not all([event_id, title, date, location, description, tag]):
            self.admin_redirect("error")
            return
        events = load_json(EVENTS_PATH, [])
        updated = False
        for event in events:
            if str(event.get("id", "")).strip() != event_id:
                continue
            event["title"] = title
            event["date"] = date
            event["location"] = location
            event["description"] = description
            event["tag"] = tag
            updated = True
            break
        if not updated:
            self.admin_redirect("error")
            return
        save_json(EVENTS_PATH, events)
        self.admin_redirect("event_updated")

    def handle_event_move(self) -> None:
        data, _ = parse_post_data(self)
        event_id = data.get("id", "").strip()
        direction = data.get("direction", "").strip()
        if direction not in {"up", "down"} or not event_id:
            self.admin_redirect("error")
            return
        events = load_json(EVENTS_PATH, [])
        reordered, changed = move_item_by_id(events, event_id, direction)
        if not changed:
            self.admin_redirect("error")
            return
        save_json(EVENTS_PATH, reordered)
        self.admin_redirect("event_moved")

    def handle_event_delete(self) -> None:
        data, _ = parse_post_data(self)
        event_id = data.get("id", "").strip()
        events = load_json(EVENTS_PATH, [])
        events = [event for event in events if event.get("id") != event_id]
        save_json(EVENTS_PATH, events)
        self.admin_redirect("event_deleted")

    def handle_video_add(self) -> None:
        data, files = parse_post_data(self)
        title = data.get("title", "").strip()
        tag = data.get("tag", "").strip()
        description = data.get("description", "").strip()
        layout = data.get("layout", "").strip()
        video_url = data.get("video_url", "").strip()
        if not all([title, tag, description]):
            self.admin_redirect("error")
            return

        stored_file = ""
        if "video_file" in files:
            upload = handle_file_upload(files["video_file"])
            if upload:
                stored_file, _ = upload

        videos = load_json(VIDEOS_PATH, [])
        videos.append(
            {
                "id": f"vid_{secrets.token_hex(4)}",
                "tag": tag,
                "title": title,
                "description": description,
                "layout": layout if layout in {"tall", "wide"} else "",
                "video_url": video_url,
                "file": stored_file,
            }
        )
        save_json(VIDEOS_PATH, videos)
        self.admin_redirect("video_added")

    def handle_video_update(self) -> None:
        data, files = parse_post_data(self)
        video_id = data.get("id", "").strip()
        title = data.get("title", "").strip()
        tag = data.get("tag", "").strip()
        description = data.get("description", "").strip()
        layout = data.get("layout", "").strip()
        video_url = data.get("video_url", "").strip()
        remove_file = "remove_file" in data
        if not all([video_id, title, tag, description]):
            self.admin_redirect("error")
            return

        videos = load_json(VIDEOS_PATH, [])
        updated = False
        for video in videos:
            if str(video.get("id", "")).strip() != video_id:
                continue
            video["title"] = title
            video["tag"] = tag
            video["description"] = description
            video["layout"] = layout if layout in {"tall", "wide"} else ""
            video["video_url"] = video_url
            current_file = str(video.get("file", "")).strip()
            if remove_file and current_file:
                current_path = UPLOAD_DIR / current_file
                if current_path.exists():
                    current_path.unlink(missing_ok=True)
                video["file"] = ""
                current_file = ""
            if "video_file" in files:
                upload = handle_file_upload(files["video_file"])
                if upload:
                    new_file, _ = upload
                    if current_file:
                        old_path = UPLOAD_DIR / current_file
                        if old_path.exists():
                            old_path.unlink(missing_ok=True)
                    video["file"] = new_file
            updated = True
            break
        if not updated:
            self.admin_redirect("error")
            return
        save_json(VIDEOS_PATH, videos)
        self.admin_redirect("video_updated")

    def handle_video_move(self) -> None:
        data, _ = parse_post_data(self)
        video_id = data.get("id", "").strip()
        direction = data.get("direction", "").strip()
        if direction not in {"up", "down"} or not video_id:
            self.admin_redirect("error")
            return
        videos = load_json(VIDEOS_PATH, [])
        reordered, changed = move_item_by_id(videos, video_id, direction)
        if not changed:
            self.admin_redirect("error")
            return
        save_json(VIDEOS_PATH, reordered)
        self.admin_redirect("video_moved")

    def handle_video_delete(self) -> None:
        data, _ = parse_post_data(self)
        video_id = data.get("id", "").strip()
        videos = load_json(VIDEOS_PATH, [])
        remaining = []
        for video in videos:
            if video.get("id") == video_id:
                file_name = video.get("file")
                if file_name:
                    file_path = UPLOAD_DIR / file_name
                    if file_path.exists():
                        file_path.unlink(missing_ok=True)
                continue
            remaining.append(video)
        save_json(VIDEOS_PATH, remaining)
        self.admin_redirect("video_deleted")

    def handle_content_update(self) -> None:
        data, files = parse_post_data(self)
        content = load_content()

        content["hero"]["eyebrow"] = data.get("hero_eyebrow", "").strip()
        content["hero"]["title"] = data.get("hero_title", "").strip()
        content["hero"]["subtitle"] = data.get("hero_subtitle", "").strip()
        stats_pairs = parse_pair_lines(data.get("hero_stats", ""))
        if stats_pairs:
            content["stats"] = [{"value": value, "label": label} for value, label in stats_pairs]

        content["bio"]["eyebrow"] = data.get("bio_eyebrow", "").strip()
        content["bio"]["name"] = data.get("bio_name", "").strip()
        paragraphs = parse_lines(data.get("bio_paragraphs", ""))
        if paragraphs:
            content["bio"]["paragraphs"] = paragraphs
        content["bio"]["signature"] = data.get("bio_signature", "").strip()
        content["bio"]["image"] = data.get("bio_image", "").strip()
        content["bio"]["image_caption"] = data.get("bio_image_caption", "").strip()
        if "bio_image_file" in files:
            upload = handle_file_upload(files["bio_image_file"])
            if upload:
                stored_file, ext = upload
                if ext in ALLOWED_IMAGE_EXT:
                    content["bio"]["image"] = f"/uploads/{stored_file}"

        content["program"]["title"] = data.get("program_title", "").strip()
        content["program"]["lead"] = data.get("program_lead", "").strip()
        content["program"]["highlight_title"] = data.get("program_highlight_title", "").strip()
        content["program"]["highlight_text"] = data.get("program_highlight_text", "").strip()
        bullets = parse_lines(data.get("program_bullets", ""))
        if bullets:
            content["program"]["bullets"] = bullets
        content["program"]["image"] = data.get("program_image", "").strip()
        content["program"]["image_caption"] = data.get("program_image_caption", "").strip()
        if "program_image_file" in files:
            upload = handle_file_upload(files["program_image_file"])
            if upload:
                stored_file, ext = upload
                if ext in ALLOWED_IMAGE_EXT:
                    content["program"]["image"] = f"/uploads/{stored_file}"

        content["contact"]["email"] = data.get("contact_email", "").strip()
        content["contact"]["phone"] = data.get("contact_phone", "").strip()
        content["contact"]["city"] = data.get("contact_city", "").strip()
        content["contact"]["instagram"] = data.get("contact_instagram", "").strip()

        sponsor_entries = parse_sponsor_lines(data.get("sponsors", ""))
        if sponsor_entries:
            content["sponsors"] = sponsor_entries

        save_json(CONTENT_PATH, content)
        self.admin_redirect("content_saved")

    def handle_smtp_test(self) -> None:
        smtp_settings = load_smtp_settings()
        ok, reason = notify_smtp_test(smtp_settings)
        if ok:
            self.redirect("/admin?admin_status=smtp_test_ok")
            return
        if reason == "smtp_disabled":
            self.redirect("/admin?admin_status=smtp_test_disabled")
            return
        if reason == "smtp_incomplete":
            self.redirect("/admin?admin_status=smtp_test_incomplete")
            return
        self.redirect("/admin?admin_status=smtp_test_failed")

    def handle_client_add(self) -> None:
        data, _ = parse_post_data(self)
        username = data.get("client_username", "").strip()
        password = data.get("client_password", "").strip()
        email = data.get("client_email", "").strip()
        skill = data.get("client_skill", "").strip()
        level = data.get("client_level", "").strip()
        goal = data.get("client_goal", "").strip()
        concerns = data.get("client_concerns", "").strip()
        approved = "client_approved" in data

        if not username or not password or not email:
            self.admin_redirect("error")
            return

        applications = load_applications()
        if find_application(applications, username):
            self.admin_redirect("client_exists")
            return

        salt, pw_hash = hash_password(password)
        application = {
            "id": f"app_{secrets.token_hex(4)}",
            "username": username,
            "email": email,
            "skill": skill,
            "level": level,
            "goal": goal,
            "concerns": concerns,
            "salt": salt,
            "hash": pw_hash,
            "approved": approved,
            "plan": copy_default_plan(),
            "created_at": int(time.time()),
        }
        applications.append(application)
        save_json(APPLICATIONS_PATH, applications)
        status = "client_added"
        if approved:
            smtp_settings = load_smtp_settings()
            queued = notify_application_decision_async(
                application,
                "approved",
                smtp_settings,
                public_base_url=self.get_public_base_url(),
            )
            status = "client_added_active_mail_queued" if queued else "client_added_active_mail_fail"
        self.admin_redirect(status)

    def handle_client_duplicate(self) -> None:
        data, _ = parse_post_data(self)
        source_id = data.get("id", "").strip()
        if not source_id:
            self.admin_redirect("error")
            return
        applications = load_applications()
        source = None
        for app in applications:
            if str(app.get("id", "")).strip() == source_id:
                source = app
                break
        if not source:
            self.admin_redirect("error")
            return
        base_username = str(source.get("username", "")).strip()
        if not base_username:
            self.admin_redirect("error")
            return
        existing_usernames = {str(app.get("username", "")).strip().lower() for app in applications}
        duplicate_username = f"{base_username}_copy"
        suffix = 2
        while duplicate_username.lower() in existing_usernames:
            duplicate_username = f"{base_username}_copy{suffix}"
            suffix += 1
        existing_emails = {str(app.get("email", "")).strip().lower() for app in applications}
        duplicate_email = str(source.get("email", "")).strip()
        if duplicate_email:
            if "@" in duplicate_email:
                local, domain = duplicate_email.split("@", 1)
                counter = 1
                candidate = f"{local}+copy@{domain}"
                while candidate.lower() in existing_emails:
                    counter += 1
                    candidate = f"{local}+copy{counter}@{domain}"
                duplicate_email = candidate
            else:
                counter = 1
                candidate = f"{duplicate_email}.copy"
                while candidate.lower() in existing_emails:
                    counter += 1
                    candidate = f"{duplicate_email}.copy{counter}"
                duplicate_email = candidate
        duplicated = {
            "id": f"app_{secrets.token_hex(4)}",
            "username": duplicate_username,
            "email": duplicate_email,
            "skill": source.get("skill", ""),
            "level": source.get("level", ""),
            "goal": source.get("goal", ""),
            "concerns": source.get("concerns", ""),
            "salt": source.get("salt", ""),
            "hash": source.get("hash", ""),
            "approved": bool(source.get("approved")),
            "plan": normalize_plan(source.get("plan")),
            "created_at": int(time.time()),
        }
        applications.append(duplicated)
        save_json(APPLICATIONS_PATH, applications)
        self.admin_redirect("client_duplicated")

    def handle_harbiz_import(self) -> None:
        data, files = parse_post_data(self)
        upload = files.get("harbiz_csv")
        if not upload:
            self.admin_redirect("error")
            return
        try:
            rows = parse_harbiz_csv(upload)
        except Exception:
            self.admin_redirect("harbiz_empty")
            return
        if not rows:
            self.admin_redirect("harbiz_empty")
            return
        default_password = data.get("default_password", "").strip()
        applications = load_applications()
        existing_emails = {str(app.get("email", "")).strip().lower() for app in applications if str(app.get("email", "")).strip()}
        imported = 0
        for row in rows:
            email = str(row.get("email", "")).strip()
            if email and email.lower() in existing_emails:
                continue
            base_username = row.get("username") or row.get("email") or row.get("name") or "alumno"
            username = unique_application_username(applications, str(base_username))
            password = default_password or secrets.token_urlsafe(9)
            salt, pw_hash = hash_password(password)
            application = {
                "id": f"app_{secrets.token_hex(4)}",
                "username": username,
                "email": email or f"{username}@aura.local",
                "skill": "Calistenia",
                "level": "",
                "goal": str(row.get("notes", "")).strip(),
                "concerns": str(row.get("phone", "")).strip(),
                "name": str(row.get("name", "")).strip(),
                "salt": salt,
                "hash": pw_hash,
                "approved": True,
                "plan": copy_default_plan(),
                "created_at": int(time.time()),
                "source": "harbiz_csv",
            }
            applications.append(application)
            if email:
                existing_emails.add(email.lower())
            imported += 1
        if not imported:
            self.admin_redirect("harbiz_empty")
            return
        save_json(APPLICATIONS_PATH, applications)
        self.admin_redirect("harbiz_imported")

    def handle_plan_import_file(self) -> None:
        data, files = parse_post_data(self)
        username = data.get("username", "").strip()
        mode = data.get("mode", "append").strip()
        upload = files.get("training_file") or files.get("training_pdf")
        if not username or not upload:
            self.admin_redirect("error")
            return
        applications = load_applications()
        app = find_application(applications, username)
        if not app:
            self.admin_redirect("error")
            return
        try:
            document_username, imported_plan = parse_training_upload(upload)
        except RuntimeError as error:
            message = str(error).lower()
            if "openpyxl" in message:
                self.admin_redirect("spreadsheet_dependency_missing")
            else:
                self.admin_redirect("pdf_dependency_missing")
            return
        except Exception:
            self.admin_redirect("training_file_error")
            return
        if document_username and document_username.strip().lower() != username.strip().lower():
            # El selector del admin manda: el texto del PDF solo sirve de comprobación humana.
            pass
        current_plan = normalize_plan(app.get("plan"))
        if mode == "replace":
            backups = app.get("plan_backups")
            if not isinstance(backups, list):
                backups = []
            backups.append({"created_at": int(time.time()), "plan": current_plan})
            app["plan_backups"] = backups[-5:]
            app["plan"] = normalize_plan(imported_plan)
        else:
            app["plan"] = merge_imported_plan(current_plan, imported_plan)
        save_json(APPLICATIONS_PATH, applications)
        plan_param = urllib.parse.quote(username)
        self.redirect(f"/admin?admin_section=portal&status=training_file_imported&plan_user={plan_param}#plan")

    def handle_plan_backups_clear(self) -> None:
        applications = load_applications()
        cleared = 0
        for app in applications:
            backups = app.get("plan_backups")
            if isinstance(backups, list) and backups:
                cleared += len(backups)
                app["plan_backups"] = []
        if cleared:
            save_json(APPLICATIONS_PATH, applications)
        self.admin_redirect(f"plan_backups_cleared_{cleared}")

    def handle_plan_update(self) -> None:
        data, _ = parse_post_data(self)
        username = data.get("username", "").strip()
        if not username:
            self.admin_redirect("error")
            return
        applications = load_applications()
        app = find_application(applications, username)
        if not app:
            self.admin_redirect("error")
            return
        plan = normalize_plan(app.get("plan"))
        plan_title = data.get("plan_title", "").strip()
        if plan_title:
            plan["title"] = plan_title
        for week_index, week in enumerate(plan.get("weeks", [])):
            week_title = data.get(f"week{week_index + 1}_title", "").strip()
            if week_title:
                week["title"] = week_title
            days = week.get("days")
            if not isinstance(days, list):
                days = []
                week["days"] = days
            for day_index, day in enumerate(days):
                day_key = f"week{week_index + 1}_day{day_index + 1}"
                day_title = data.get(f"{day_key}_title", "").strip()
                rest_flag = f"{day_key}_rest" in data
                old_items = day.get("items", []) if isinstance(day.get("items"), list) else []
                day_text_key = f"{day_key}_text"
                if day_text_key in data:
                    items = parse_day_items(data.get(day_text_key, ""))
                else:
                    items = parse_plan_items_from_form(data, week_index + 1, day_index + 1)
                for item_pos, parsed_item in enumerate(items):
                    if item_pos >= len(old_items):
                        continue
                    old_item = old_items[item_pos]
                    if not isinstance(old_item, dict):
                        continue
                    preserve_item_progress(parsed_item, old_item)
                day["title"] = day_title
                day["rest"] = rest_flag
                day["items"] = [] if rest_flag else items
        app["plan"] = plan
        save_json(APPLICATIONS_PATH, applications)
        plan_param = urllib.parse.quote(username)
        self.redirect(
            f"/admin?admin_section=portal&status=plan_saved&plan_user={plan_param}#plan"
        )

    def handle_day_update(self) -> None:
        cookie_header = self.headers.get("Cookie")
        portal_user = get_session_user(cookie_header, USER_SESSION_COOKIE, "user")
        if not portal_user:
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        data, _ = parse_post_data(self)
        try:
            week_index = int(data.get("week", "0")) - 1
            day_index = int(data.get("day", "0")) - 1
        except ValueError:
            self.redirect("/portal")
            return
        status = data.get("status", "").strip()
        status_note = data.get("status_note", "").strip()
        feedback = data.get("feedback", "").strip()

        applications = load_applications()
        app = find_application(applications, portal_user)
        if not app:
            self.redirect("/portal")
            return
        plan = normalize_plan(app.get("plan"))
        if week_index < 0 or week_index >= len(plan.get("weeks", [])):
            self.redirect("/portal")
            return
        days = plan["weeks"][week_index].get("days", [])
        if day_index < 0 or day_index >= len(days):
            self.redirect("/portal")
            return
        day = plan["weeks"][week_index]["days"][day_index]
        if status in {"done", "partial", "missed"}:
            day["status"] = status
        if "status_note" in data:
            day["status_note"] = status_note
        if "feedback" in data:
            day["feedback"] = feedback
        app["plan"] = plan
        save_json(APPLICATIONS_PATH, applications)
        self.redirect(f"/portal?week={week_index + 1}#week{week_index + 1}")

    def handle_item_update(self) -> None:
        cookie_header = self.headers.get("Cookie")
        portal_user = get_session_user(cookie_header, USER_SESSION_COOKIE, "user")
        if not portal_user:
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        data, _ = parse_post_data(self)
        try:
            week_index = int(data.get("week", "0")) - 1
            day_index = int(data.get("day", "0")) - 1
            item_index = int(data.get("item", "0")) - 1
            sub_index_raw = data.get("sub_item", "").strip()
            sub_index = int(sub_index_raw) - 1 if sub_index_raw else None
        except ValueError:
            if self.wants_json():
                self.send_json({"ok": False, "error": "invalid_index"}, HTTPStatus.BAD_REQUEST)
                return
            self.redirect("/portal")
            return
        if week_index < 0 or day_index < 0 or item_index < 0:
            if self.wants_json():
                self.send_json({"ok": False, "error": "invalid_index"}, HTTPStatus.BAD_REQUEST)
                return
            self.redirect("/portal")
            return
        status = data.get("status", "").strip()
        status_note = data.get("status_note", "").strip()
        student_note = data.get("student_note", "").strip()

        applications = load_applications()
        app = find_application(applications, portal_user)
        if not app:
            if self.wants_json():
                self.send_json({"ok": False, "error": "student_not_found"}, HTTPStatus.NOT_FOUND)
                return
            self.redirect("/portal")
            return
        plan = normalize_plan(app.get("plan"))
        if week_index >= len(plan.get("weeks", [])):
            if self.wants_json():
                self.send_json({"ok": False, "error": "invalid_index"}, HTTPStatus.BAD_REQUEST)
                return
            self.redirect("/portal")
            return
        days = plan["weeks"][week_index].get("days", [])
        if day_index >= len(days):
            if self.wants_json():
                self.send_json({"ok": False, "error": "invalid_index"}, HTTPStatus.BAD_REQUEST)
                return
            self.redirect("/portal")
            return
        day = plan["weeks"][week_index]["days"][day_index]
        items = day.get("items", [])
        if item_index >= len(items):
            if self.wants_json():
                self.send_json({"ok": False, "error": "item_not_found"}, HTTPStatus.NOT_FOUND)
                return
            self.redirect(f"/portal?week={week_index + 1}#week{week_index + 1}")
            return
        item = items[item_index]
        if not isinstance(item, dict):
            if self.wants_json():
                self.send_json({"ok": False, "error": "item_not_found"}, HTTPStatus.NOT_FOUND)
                return
            self.redirect(f"/portal?week={week_index + 1}#week{week_index + 1}")
            return
        target_item = item
        if sub_index is not None:
            exercises = item.get("exercises")
            if not isinstance(exercises, list) or sub_index < 0 or sub_index >= len(exercises):
                if self.wants_json():
                    self.send_json({"ok": False, "error": "sub_item_not_found"}, HTTPStatus.NOT_FOUND)
                    return
                self.redirect(f"/portal?week={week_index + 1}#week{week_index + 1}")
                return
            target_item = exercises[sub_index]
            if not isinstance(target_item, dict):
                if self.wants_json():
                    self.send_json({"ok": False, "error": "sub_item_not_found"}, HTTPStatus.NOT_FOUND)
                    return
                self.redirect(f"/portal?week={week_index + 1}#week{week_index + 1}")
                return
        if status in {"done", "missed"}:
            target_item["status"] = status
        target_item["status_note"] = status_note
        target_item["student_note"] = student_note
        app["plan"] = plan
        save_json(APPLICATIONS_PATH, applications)
        if self.wants_json():
            week_stats = compute_week_progress(plan["weeks"][week_index])
            day_stats = compute_day_progress(day)
            status_label, status_class = portal_item_status(target_item)
            self.send_json(
                {
                    "ok": True,
                    "status": target_item.get("status", ""),
                    "status_label": status_label,
                    "status_class": status_class,
                    "status_note": target_item.get("status_note", ""),
                    "student_note": target_item.get("student_note", ""),
                    "week": week_index + 1,
                    "week_stats": week_stats,
                    "day_stats": day_stats,
                }
            )
            return
        self.redirect(f"/portal?week={week_index + 1}#week{week_index + 1}")

    def handle_week_update(self) -> None:
        cookie_header = self.headers.get("Cookie")
        portal_user = get_session_user(cookie_header, USER_SESSION_COOKIE, "user")
        if not portal_user:
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        data, _ = parse_post_data(self)
        try:
            week_index = int(data.get("week", "0")) - 1
        except ValueError:
            if self.wants_json():
                self.send_json({"ok": False, "error": "invalid_week"}, HTTPStatus.BAD_REQUEST)
                return
            self.redirect("/portal")
            return
        summary = data.get("summary", "").strip()
        applications = load_applications()
        app = find_application(applications, portal_user)
        if not app:
            if self.wants_json():
                self.send_json({"ok": False, "error": "student_not_found"}, HTTPStatus.NOT_FOUND)
                return
            self.redirect("/portal")
            return
        plan = normalize_plan(app.get("plan"))
        if week_index < 0 or week_index >= len(plan.get("weeks", [])):
            if self.wants_json():
                self.send_json({"ok": False, "error": "invalid_week"}, HTTPStatus.BAD_REQUEST)
                return
            self.redirect("/portal")
            return
        plan["weeks"][week_index]["summary"] = summary
        app["plan"] = plan
        save_json(APPLICATIONS_PATH, applications)
        if self.wants_json():
            self.send_json({"ok": True, "week": week_index + 1, "summary": summary})
            return
        self.redirect(f"/portal?week={week_index + 1}#week{week_index + 1}")

    def handle_portal_chat_send(self) -> None:
        cookie_header = self.headers.get("Cookie")
        portal_user = get_session_user(cookie_header, USER_SESSION_COOKIE, "user")
        if not portal_user:
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        data, _ = parse_post_data(self)
        text = data.get("text", "").strip()
        if not text:
            self.redirect("/portal")
            return
        chats = load_json(CHATS_PATH, [])
        if not isinstance(chats, list):
            chats = []
        chats.append(
            {
                "id": f"chat_{secrets.token_hex(4)}",
                "username": portal_user,
                "author": "user",
                "text": text,
                "created_at": int(time.time()),
            }
        )
        save_json(CHATS_PATH, chats)
        self.redirect("/portal")

    def handle_admin_chat_send(self) -> None:
        data, _ = parse_post_data(self)
        username = data.get("username", "").strip()
        text = data.get("text", "").strip()
        if not username or not text:
            self.admin_redirect("error")
            return
        applications = load_applications()
        app = find_application(applications, username)
        if not app:
            self.admin_redirect("error")
            return
        chats = load_json(CHATS_PATH, [])
        if not isinstance(chats, list):
            chats = []
        chats.append(
            {
                "id": f"chat_{secrets.token_hex(4)}",
                "username": app.get("username", username),
                "author": "coach",
                "text": text,
                "created_at": int(time.time()),
            }
        )
        save_json(CHATS_PATH, chats)
        plan_param = urllib.parse.quote(app.get("username", username))
        self.redirect(f"/admin?admin_section=portal&plan_user={plan_param}#plan")

    def handle_submission_add(self) -> None:
        self.redirect("/portal?access=user_upload_disabled")

    def handle_submission_comment(self) -> None:
        data, _ = parse_post_data(self)
        sub_id = data.get("id", "").strip()
        comment = data.get("comment", "").strip()
        if not sub_id or not comment:
            self.admin_redirect("error")
            return
        submissions = load_submissions()
        updated = False
        for sub in submissions:
            if sub.get("id") == sub_id:
                sub.setdefault("comments", []).append(
                    {"text": comment, "created_at": int(time.time())}
                )
                updated = True
                break
        if updated:
            save_json(SUBMISSIONS_PATH, submissions)
            self.admin_redirect("comment_added")
        else:
            self.admin_redirect("error")

    def handle_submission_delete(self) -> None:
        data, _ = parse_post_data(self)
        sub_id = data.get("id", "").strip()
        submissions = load_submissions()
        remaining = []
        for sub in submissions:
            if sub.get("id") == sub_id:
                file_name = sub.get("file")
                if file_name:
                    file_path = UPLOAD_DIR / file_name
                    if file_path.exists():
                        file_path.unlink(missing_ok=True)
                continue
            remaining.append(sub)
        save_json(SUBMISSIONS_PATH, remaining)
        self.admin_redirect("submission_deleted")

    def handle_application_approve(self) -> None:
        data, _ = parse_post_data(self)
        app_id = data.get("id", "").strip()
        applications = load_applications()
        updated = False
        target_app = None
        for app in applications:
            if app.get("id") == app_id:
                app["approved"] = True
                updated = True
                target_app = app
                break
        if updated:
            save_json(APPLICATIONS_PATH, applications)
            smtp_settings = load_smtp_settings()
            queued = notify_application_decision_async(
                target_app or {},
                "approved",
                smtp_settings,
                public_base_url=self.get_public_base_url(),
            )
            self.admin_redirect("app_approved_mail_queued" if queued else "app_approved_mail_fail")
        else:
            self.admin_redirect("error")

    def handle_application_delete(self) -> None:
        data, _ = parse_post_data(self)
        app_id = data.get("id", "").strip()
        applications = load_applications()
        target_app = None
        remaining = []
        for app in applications:
            if app.get("id") == app_id and target_app is None:
                target_app = app
                continue
            remaining.append(app)
        if not target_app:
            self.admin_redirect("error")
            return
        applications = remaining
        save_json(APPLICATIONS_PATH, applications)
        smtp_settings = load_smtp_settings()
        queued = notify_application_decision_async(
            target_app,
            "rejected",
            smtp_settings,
            public_base_url=self.get_public_base_url(),
        )
        self.admin_redirect("app_deleted_mail_queued" if queued else "app_deleted_mail_fail")


def run_server(port: int | None = None, host: str | None = None) -> None:
    try:
        ensure_data_files()
    except StoragePersistenceError as exc:
        print(f"Error de persistencia: {exc}")
        raise SystemExit(1) from exc
    if port is None:
        port = int(os.environ.get("PORT", "8000"))
    if host is None:
        host = os.environ.get("HOST", "0.0.0.0")
    server_address = (host, port)
    httpd = ThreadingHTTPServer(server_address, AuraHandler)
    if REQUIRE_DB_STORAGE:
        print("Modo persistente estricto activo: NEON obligatorio (sin fallback a JSON local).")
    if db_enabled():
        print(
            "Database URL detectada en "
            f"{DATABASE_URL_SOURCE or 'DATABASE_URL'} | driver="
            f"{'psycopg' if psycopg is not None else ('psycopg2' if psycopg2 is not None else 'none')}"
        )
        if DB_LAST_ERROR:
            print(f"Advertencia DB: {DB_LAST_ERROR}")
    else:
        print("Database URL no detectada. Modo JSON local temporal.")
    print(f"Serving on http://{host}:{port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    run_server()
