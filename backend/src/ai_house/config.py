"""Конфигурация веб-чата: загрузка и валидация настроек из окружения."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ai_house.intents import COOP, LIVING_ROOM, LIVING_ROOM_CAT, OUTDOOR
from ai_house.voice_tts import (
    VOICE_TTS_MODEL_ID_PATTERN,
    VOICE_TTS_SAMPLE_RATES,
    VOICE_TTS_SPEAKER_PATTERN,
)

_MIN_PASSWORD_LENGTH = 12
_MIN_SECRET_LENGTH = 32
_DEFAULT_TTL_SECONDS = 604_800
_DEFAULT_FRIGATE_URL = "http://frigate:5000"
_DEFAULT_FRIGATE_TIMEOUT = 3.0
_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})
_FALSE_VALUES = frozenset({"false", "0", "no", "off", ""})
_DEFAULT_LLM_BASE_URL = "https://api.deepseek.com"
_DEFAULT_LLM_MODEL = "deepseek-flash"
_DEFAULT_LLM_TIMEOUT_SECONDS = 30.0
_MIN_LLM_TOOL_ROUNDS = 1
_MAX_LLM_TOOL_ROUNDS = 10
_DEFAULT_LLM_MAX_TOOL_ROUNDS = 4
_MIN_LLM_MAX_TOKENS = 1
_MAX_LLM_MAX_TOKENS = 8192
_DEFAULT_LLM_MAX_TOKENS = 1024
_MAX_LLM_SYSTEM_PROMPT_EXTRA_LENGTH = 4000
_KNOWN_CAMERAS = frozenset({LIVING_ROOM, LIVING_ROOM_CAT, OUTDOOR, COOP})
_DEFAULT_HOUSE_TIMEZONE = "Europe/Moscow"
_DEFAULT_TELEGRAM_API_BASE_URL = "https://api.telegram.org"
_DEFAULT_TELEGRAM_POLL_TIMEOUT_SECONDS = 25  # < 30, чтобы контейнер успевал останавливаться
_MIN_TELEGRAM_POLL_TIMEOUT_SECONDS = 1
_MAX_TELEGRAM_POLL_TIMEOUT_SECONDS = 60
_DEFAULT_POSTGRES_HOST = "postgres"
_DEFAULT_POSTGRES_PORT = 5432
_MIN_POSTGRES_PORT = 1
_MAX_POSTGRES_PORT = 65535
_DEFAULT_POSTGRES_DB = "ai_house"
_DEFAULT_POSTGRES_USER = "ai_house"
_DEFAULT_POSTGRES_COMMAND_TIMEOUT_SECONDS = 3.0
_DEFAULT_FRIGATE_NOTIFY_ENABLED = True
_MIN_FRIGATE_NOTIFY_POLL_SECONDS = 0.5
_MAX_FRIGATE_NOTIFY_POLL_SECONDS = 60.0
_DEFAULT_FRIGATE_NOTIFY_POLL_SECONDS = 2.0
_DEFAULT_FRIGATE_NOTIFY_CAMERAS = "living_room,outdoor"
_DEFAULT_FRIGATE_NOTIFY_LABELS = (
    "person,bicycle,car,motorcycle,bus,boat,bird,cat,dog,horse,"
    "sheep,cow,bear,elephant,giraffe,zebra,backpack,handbag,suitcase"
)
_MIN_FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS = 10.0
_MAX_FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS = 3600.0
_DEFAULT_FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS = 180.0
_MIN_FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS = 0.0
_MAX_FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS = 120.0
_DEFAULT_FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS = 10.0
_MIN_FRIGATE_NOTIFY_RETENTION_DAYS = 1
_MAX_FRIGATE_NOTIFY_RETENTION_DAYS = 365
_DEFAULT_FRIGATE_NOTIFY_RETENTION_DAYS = 30
_MIN_FRIGATE_NOTIFY_MAX_ATTEMPTS = 1
_MAX_FRIGATE_NOTIFY_MAX_ATTEMPTS = 20
_DEFAULT_FRIGATE_NOTIFY_MAX_ATTEMPTS = 5
_MIN_FRIGATE_NOTIFY_EVENT_MAX_SECONDS = 10
_MAX_FRIGATE_NOTIFY_EVENT_MAX_SECONDS = 3600
_DEFAULT_FRIGATE_NOTIFY_EVENT_MAX_SECONDS = 60
_MIN_FRIGATE_NOTIFY_VIDEO_MIN_SECONDS = 0.0
_MAX_FRIGATE_NOTIFY_VIDEO_MIN_SECONDS = 600.0
_DEFAULT_FRIGATE_NOTIFY_VIDEO_MIN_SECONDS = 5.0
_MIN_FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS = 0.0
_MAX_FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS = 120.0
_DEFAULT_FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS = 12.0
_MIN_FRIGATE_NOTIFY_VIDEO_MAX_BYTES = 1_048_576
_MAX_FRIGATE_NOTIFY_VIDEO_MAX_BYTES = 524_288_000
_DEFAULT_FRIGATE_NOTIFY_VIDEO_MAX_BYTES = 52_428_800  # 50 MiB
_DEFAULT_VISION_SCENARIOS_ENABLED = True
_MIN_VISION_SCENARIOS_POLL_SECONDS = 0.5
_MAX_VISION_SCENARIOS_POLL_SECONDS = 60.0
_DEFAULT_VISION_SCENARIOS_POLL_SECONDS = 2.0
_MIN_VISION_SCENARIOS_MAX_VISION_CALLS_PER_HOUR = 1
_MAX_VISION_SCENARIOS_MAX_VISION_CALLS_PER_HOUR = 1000
_DEFAULT_VISION_SCENARIOS_MAX_VISION_CALLS_PER_HOUR = 20
_DEFAULT_VISION_SCENARIOS_MIN_CONFIDENCE = 0.8
_MIN_VISION_SCENARIOS_RETENTION_DAYS = 1
_MAX_VISION_SCENARIOS_RETENTION_DAYS = 365
_DEFAULT_VISION_SCENARIOS_RETENTION_DAYS = 30
_MIN_VISION_SCENARIOS_MAX_ATTEMPTS = 1
_MAX_VISION_SCENARIOS_MAX_ATTEMPTS = 20
_DEFAULT_VISION_SCENARIOS_MAX_ATTEMPTS = 5
_MIN_VISION_SCENARIOS_DWELL_GAP_SECONDS = 1.0
_MAX_VISION_SCENARIOS_DWELL_GAP_SECONDS = 3600.0
_DEFAULT_VISION_SCENARIOS_DWELL_GAP_SECONDS = 10.0
_MIN_VISION_SCENARIOS_SNAPSHOT_WAIT_SECONDS = 0.0
_MAX_VISION_SCENARIOS_SNAPSHOT_WAIT_SECONDS = 3600.0
_DEFAULT_VISION_SCENARIOS_SNAPSHOT_WAIT_SECONDS = 300.0
_MIN_DEBUG_LOG_RETENTION_DAYS = 1
_MAX_DEBUG_LOG_RETENTION_DAYS = 365
_DEFAULT_DEBUG_LOG_RETENTION_DAYS = 30
_MIN_CONVERSATION_RETENTION_DAYS = 1
_MAX_CONVERSATION_RETENTION_DAYS = 365
_DEFAULT_CONVERSATION_RETENTION_DAYS = 30
_MIN_NOTIFICATION_EVENTS_RETENTION_DAYS = 1
_MAX_NOTIFICATION_EVENTS_RETENTION_DAYS = 365
_DEFAULT_NOTIFICATION_EVENTS_RETENTION_DAYS = 30
_DEFAULT_VOICE_AGENT_SOCKET = "/run/voice-agent/agent.sock"
# Клиентский таймаут должен покрывать connect (15 с) + ожидание sink (15 с) агента.
_DEFAULT_VOICE_AGENT_TIMEOUT_SECONDS = 45.0
# Таймаут воспроизведения: запас на connect/sink (до 30 с) + длинный WAV (до 120 с).
_DEFAULT_VOICE_AGENT_PLAY_TIMEOUT_SECONDS = 180.0
_MIN_VOICE_AGENT_TIMEOUT_SECONDS = 0.1
_MAX_VOICE_AGENT_TIMEOUT_SECONDS = 300.0
_MIN_VOICE_AGENT_PLAY_TIMEOUT_SECONDS = 0.1
_MAX_VOICE_AGENT_PLAY_TIMEOUT_SECONDS = 600.0
# 16 МиБ: PCM16 mono 48 кГц × 120 с ≈ 11,5 МБ > 10 МиБ.
_DEFAULT_VOICE_MAX_WAV_BYTES = 16 * 1024 * 1024
_MIN_VOICE_MAX_WAV_BYTES = 1024
_MAX_VOICE_MAX_WAV_BYTES = 100 * 1024 * 1024
# Запас под длинную озвучку чата (до 1000 символов ≈ 70–90 с).
_DEFAULT_VOICE_MAX_WAV_DURATION_SECONDS = 120.0
_MIN_VOICE_MAX_WAV_DURATION_SECONDS = 0.5
_MAX_VOICE_MAX_WAV_DURATION_SECONDS = 600.0
_DEFAULT_VOICE_NOTIFY_ENABLED = False
_MIN_VOICE_NOTIFY_POLL_SECONDS = 0.5
_MAX_VOICE_NOTIFY_POLL_SECONDS = 60.0
_DEFAULT_VOICE_NOTIFY_POLL_SECONDS = 2.0
_MAC_PATTERN = r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$"
_MAC_RE = re.compile(_MAC_PATTERN)
_SINK_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_SPEAKER_RE = re.compile(VOICE_TTS_SPEAKER_PATTERN)
_MODEL_ID_RE = re.compile(VOICE_TTS_MODEL_ID_PATTERN)
_DEFAULT_VOICE_TTS_MODEL_ID = "v5_6_ru"
_DEFAULT_VOICE_TTS_MODEL_PATH = "/models/silero/v5_6_ru.pt"
_DEFAULT_VOICE_TTS_SPEAKER = "baya"
_DEFAULT_VOICE_TTS_SAMPLE_RATE = 48000
_MIN_VOICE_TTS_THREADS = 1
_MAX_VOICE_TTS_THREADS = 16
_DEFAULT_VOICE_TTS_THREADS = 1
_MIN_VOICE_TTS_MAX_TEXT_LENGTH = 1
_MAX_VOICE_TTS_MAX_TEXT_LENGTH = 5000
# Лимит текста сценариев (голосовых уведомлений сценариев).
_DEFAULT_VOICE_TTS_MAX_TEXT_LENGTH = 500
_MIN_VOICE_CHAT_MAX_TEXT_LENGTH = 1
_MAX_VOICE_CHAT_MAX_TEXT_LENGTH = 5000
# Отдельный лимит озвучки ответов чата: не зависит от лимита сценариев.
_DEFAULT_VOICE_CHAT_MAX_TEXT_LENGTH = 1000
_MIN_VOICE_DELIVERY_MAX_ATTEMPTS = 1
_MAX_VOICE_DELIVERY_MAX_ATTEMPTS = 20
_DEFAULT_VOICE_DELIVERY_MAX_ATTEMPTS = 5
_MIN_VOICE_DELIVERY_MAX_AGE_SECONDS = 10.0
_MAX_VOICE_DELIVERY_MAX_AGE_SECONDS = 86400.0
_DEFAULT_VOICE_DELIVERY_MAX_AGE_SECONDS = 300.0
_MIN_VOICE_CHAT_MAX_AGE_SECONDS = 10.0
_MAX_VOICE_CHAT_MAX_AGE_SECONDS = 600.0
_DEFAULT_VOICE_CHAT_MAX_AGE_SECONDS = 120.0
_MIN_VOICE_MESSAGE_RETENTION_DAYS = 1
_MAX_VOICE_MESSAGE_RETENTION_DAYS = 365
_DEFAULT_VOICE_MESSAGE_RETENTION_DAYS = 30
# --- Голосовой ввод (speech-worker, ADR-0014) ---
_DEFAULT_SPEECH_ENABLED = False
_MIN_SPEECH_POLL_SECONDS = 0.2
_MAX_SPEECH_POLL_SECONDS = 60.0
_DEFAULT_SPEECH_POLL_SECONDS = 1.0
_MIN_SPEECH_THREADS = 1
_MAX_SPEECH_THREADS = 16
_DEFAULT_SPEECH_THREADS = 1
_SPEECH_BRAIN_MODES = frozenset({"deterministic", "normal"})
_DEFAULT_SPEECH_BRAIN_MODE = "deterministic"
_DEFAULT_SPEECH_ENQUEUE_VOICE = False
_MIN_SPEECH_MAX_ATTEMPTS = 1
_MAX_SPEECH_MAX_ATTEMPTS = 20
_DEFAULT_SPEECH_MAX_ATTEMPTS = 3
_MIN_SPEECH_RETRY_BACKOFF_SECONDS = 0.1
_MAX_SPEECH_RETRY_BACKOFF_SECONDS = 300.0
_DEFAULT_SPEECH_RETRY_BACKOFF_SECONDS = 5.0
_DEFAULT_SPEECH_WAKE_MODEL_NAME = "nafanya"
_DEFAULT_SPEECH_WAKE_MODEL_PATH = "/models/wake/nafanya.onnx"
_DEFAULT_SPEECH_WAKE_MEL_MODEL_PATH = "/models/wake/melspectrogram.onnx"
_DEFAULT_SPEECH_WAKE_EMBEDDING_MODEL_PATH = "/models/wake/embedding_model.onnx"
_DEFAULT_SPEECH_VAD_MODEL_PATH = "/models/wake/silero_vad.onnx"
_DEFAULT_SPEECH_STT_MODEL_NAME = "gigaam-v4-e2e-ctc"
_DEFAULT_SPEECH_STT_MODEL_PATH = "/models/stt/gigaam-v4-e2e-ctc-int8"
_DEFAULT_SPEECH_STT_MODEL_REVISION = "8dc5855a691fb7f77081a46bf74c33980647c137"
_DEFAULT_SPEECH_STT_QUANTIZATION = "int8"
_DEFAULT_SPEECH_WAKE_THRESHOLD = 0.5
_DEFAULT_SPEECH_VAD_THRESHOLD = 0.5
_MIN_SPEECH_VAD_PREROLL_MS = 1
_MAX_SPEECH_VAD_PREROLL_MS = 2000
_DEFAULT_SPEECH_VAD_PREROLL_MS = 300
_MIN_SPEECH_VAD_PAUSE_MS = 100
_MAX_SPEECH_VAD_PAUSE_MS = 5000
_DEFAULT_SPEECH_VAD_PAUSE_MS = 700
_MIN_SPEECH_MIN_SPEECH_MS = 1
_MAX_SPEECH_MIN_SPEECH_MS = 5000
_DEFAULT_SPEECH_MIN_SPEECH_MS = 200
_MIN_SPEECH_MAX_COMMAND_SECONDS = 1.0
_MAX_SPEECH_MAX_COMMAND_SECONDS = 60.0
_DEFAULT_SPEECH_MAX_COMMAND_SECONDS = 15.0
_MIN_SPEECH_MAX_AUDIO_SECONDS = 1.0
_MAX_SPEECH_MAX_AUDIO_SECONDS = 120.0
_DEFAULT_SPEECH_MAX_AUDIO_SECONDS = 30.0
_MIN_SPEECH_MAX_AUDIO_BYTES = 1024
_MAX_SPEECH_MAX_AUDIO_BYTES = 100 * 1024 * 1024
_DEFAULT_SPEECH_MAX_AUDIO_BYTES = 16 * 1024 * 1024
_DEFAULT_SPEECH_INBOX_DIR = "/run/speech-worker/inbox"
_DEFAULT_SPEECH_HEARTBEAT_PATH = "/run/speech-worker/heartbeat"
_MIN_SPEECH_RETENTION_DAYS = 1
_MAX_SPEECH_RETENTION_DAYS = 365
_DEFAULT_SPEECH_RETENTION_DAYS = 30
_SPEECH_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_SPEECH_REVISION_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SPEECH_QUANTIZATION_RE = re.compile(r"^[a-z0-9]{1,16}$")
# --- Захват микрофона (speech-worker, ADR-0015) ---
_SPEECH_AUDIO_SOURCES = frozenset({"inbox", "microphone"})
_DEFAULT_SPEECH_AUDIO_SOURCE = "inbox"
_DEFAULT_SPEECH_MICROPHONE_SOURCE = "alsa_input.usb-ME6S_MS_N-B_R-UN__3db_ME6S-00.mono-fallback"
_SPEECH_MICROPHONE_SOURCE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,256}$")
_MIN_SPEECH_MICROPHONE_BUFFER_SECONDS = 1
_MAX_SPEECH_MICROPHONE_BUFFER_SECONDS = 120
_DEFAULT_SPEECH_MICROPHONE_BUFFER_SECONDS = 30
_MIN_SPEECH_MICROPHONE_RECONNECT_BACKOFF_SECONDS = 0.1
_MAX_SPEECH_MICROPHONE_RECONNECT_BACKOFF_SECONDS = 60.0
_DEFAULT_SPEECH_MICROPHONE_RECONNECT_BACKOFF_SECONDS = 1.0
_MIN_SPEECH_MICROPHONE_RECONNECT_MAX_BACKOFF_SECONDS = 0.1
_MAX_SPEECH_MICROPHONE_RECONNECT_MAX_BACKOFF_SECONDS = 300.0
_DEFAULT_SPEECH_MICROPHONE_RECONNECT_MAX_BACKOFF_SECONDS = 30.0
_MIN_SPEECH_MICROPHONE_GAIN_DB = -60.0
_MAX_SPEECH_MICROPHONE_GAIN_DB = 60.0
_DEFAULT_SPEECH_MICROPHONE_GAIN_DB = 0.0
# --- Учёт яиц в курятнике (egg-tracker, ADR-0016) ---
_DEFAULT_EGG_TRACKER_ENABLED = False
_DEFAULT_EGG_CAMERA = COOP
_DEFAULT_EGG_ZONE = "nest"
_EGG_ZONE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_DEFAULT_EGG_POLL_SECONDS = 5.0
_MIN_EGG_POLL_SECONDS = 0.5
_MAX_EGG_POLL_SECONDS = 60.0
_DEFAULT_EGG_QUIET_SECONDS = 120.0
_DEFAULT_EGG_RETRY_SECONDS = 300.0
_DEFAULT_EGG_MIN_CONFIDENCE = 0.7
_DEFAULT_EGG_MAX_VISION_CALLS_PER_HOUR = 20
_MIN_EGG_MAX_VISION_CALLS_PER_HOUR = 1
_MAX_EGG_MAX_VISION_CALLS_PER_HOUR = 1000
_DEFAULT_EGG_IDLE_COUNT_HOURS = 6.0
_DEFAULT_EGG_NIGHT_RECOUNT_HOUR = 23
_DEFAULT_EGG_RETENTION_DAYS = 30
_MIN_EGG_RETENTION_DAYS = 1
_MAX_EGG_RETENTION_DAYS = 365
_DEFAULT_EGG_PHOTO_MAX_ATTEMPTS = 10
_MIN_EGG_PHOTO_MAX_ATTEMPTS = 1
_MAX_EGG_PHOTO_MAX_ATTEMPTS = 1000
_DEFAULT_EGG_PHOTO_DIR = "/srv/ai-house/data/eggs"
_MAX_EGG_VISION_PROMPT_LENGTH = 4000
# Прямоугольник зоны nest камеры coop относительно кадра 0..1 (x1,y1,x2,y2).
_DEFAULT_EGG_VISION_CROP = (0.41, 0.21, 0.82, 0.93)
_DEFAULT_EGG_VISION_MAX_SIDE = 1024
_MIN_EGG_VISION_MAX_SIDE = 128
_MAX_EGG_VISION_MAX_SIDE = 4096


class SettingsError(ValueError):
    """Невалидная или неполная конфигурация. Значения секретов в сообщение не попадают."""


@dataclass(frozen=True)
class Settings:
    """Типизированные настройки приложения (все секреты — только из окружения)."""

    webchat_password: str
    webchat_session_secret: str
    cookie_secure: bool = False
    session_ttl_seconds: int = _DEFAULT_TTL_SECONDS
    frigate_url: str = _DEFAULT_FRIGATE_URL
    frigate_timeout_seconds: float = _DEFAULT_FRIGATE_TIMEOUT
    llm_api_key: str = ""  # пусто — LLM выключена, чат работает в детерминированном режиме
    llm_base_url: str = _DEFAULT_LLM_BASE_URL
    llm_model: str = _DEFAULT_LLM_MODEL
    llm_timeout_seconds: float = _DEFAULT_LLM_TIMEOUT_SECONDS
    llm_max_tool_rounds: int = _DEFAULT_LLM_MAX_TOOL_ROUNDS
    llm_max_tokens: int = _DEFAULT_LLM_MAX_TOKENS
    llm_system_prompt_extra: str = ""  # дополнение к базовому промпту (только серверный .env)
    cloud_vision_cameras: frozenset[str] = frozenset()  # пусто — кадры в облако не уходят
    house_timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo(_DEFAULT_HOUSE_TIMEZONE))
    telegram_bot_token: str = ""  # пусто — Telegram-бот выключен
    telegram_allowed_user_ids: frozenset[int] = frozenset()
    telegram_proxy_url: str = ""  # пусто — без прокси
    telegram_api_base_url: str = _DEFAULT_TELEGRAM_API_BASE_URL
    telegram_poll_timeout_seconds: int = _DEFAULT_TELEGRAM_POLL_TIMEOUT_SECONDS
    postgres_host: str = _DEFAULT_POSTGRES_HOST
    postgres_port: int = _DEFAULT_POSTGRES_PORT
    postgres_db: str = _DEFAULT_POSTGRES_DB
    postgres_user: str = _DEFAULT_POSTGRES_USER
    postgres_password: str = ""  # пусто — БД не настроена, приложение работает без неё
    postgres_command_timeout_seconds: float = _DEFAULT_POSTGRES_COMMAND_TIMEOUT_SECONDS
    frigate_notify_enabled: bool = _DEFAULT_FRIGATE_NOTIFY_ENABLED
    frigate_notify_poll_seconds: float = _DEFAULT_FRIGATE_NOTIFY_POLL_SECONDS
    frigate_notify_cameras: tuple[str, ...] = ("living_room", "outdoor")
    frigate_notify_labels: tuple[str, ...] = (
        "person",
        "bicycle",
        "car",
        "motorcycle",
        "bus",
        "boat",
        "bird",
        "cat",
        "dog",
        "horse",
        "sheep",
        "cow",
        "bear",
        "elephant",
        "giraffe",
        "zebra",
        "backpack",
        "handbag",
        "suitcase",
    )
    frigate_notify_max_event_age_seconds: float = _DEFAULT_FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS
    frigate_notify_snapshot_wait_seconds: float = _DEFAULT_FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS
    frigate_notify_retention_days: int = _DEFAULT_FRIGATE_NOTIFY_RETENTION_DAYS
    frigate_notify_max_attempts: int = _DEFAULT_FRIGATE_NOTIFY_MAX_ATTEMPTS
    frigate_notify_event_max_seconds: int = _DEFAULT_FRIGATE_NOTIFY_EVENT_MAX_SECONDS
    frigate_notify_video_min_seconds: float = _DEFAULT_FRIGATE_NOTIFY_VIDEO_MIN_SECONDS
    frigate_notify_video_delay_seconds: float = _DEFAULT_FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS
    frigate_notify_video_max_bytes: int = _DEFAULT_FRIGATE_NOTIFY_VIDEO_MAX_BYTES
    vision_scenarios_enabled: bool = _DEFAULT_VISION_SCENARIOS_ENABLED
    vision_scenarios_poll_seconds: float = _DEFAULT_VISION_SCENARIOS_POLL_SECONDS
    vision_scenarios_max_vision_calls_per_hour: int = (
        _DEFAULT_VISION_SCENARIOS_MAX_VISION_CALLS_PER_HOUR
    )
    vision_scenarios_min_confidence: float = _DEFAULT_VISION_SCENARIOS_MIN_CONFIDENCE
    vision_scenarios_retention_days: int = _DEFAULT_VISION_SCENARIOS_RETENTION_DAYS
    vision_scenarios_max_attempts: int = _DEFAULT_VISION_SCENARIOS_MAX_ATTEMPTS
    vision_scenarios_dwell_gap_seconds: float = _DEFAULT_VISION_SCENARIOS_DWELL_GAP_SECONDS
    vision_scenarios_snapshot_wait_seconds: float = _DEFAULT_VISION_SCENARIOS_SNAPSHOT_WAIT_SECONDS
    debug_log_retention_days: int = _DEFAULT_DEBUG_LOG_RETENTION_DAYS
    conversation_retention_days: int = _DEFAULT_CONVERSATION_RETENTION_DAYS
    notification_events_retention_days: int = _DEFAULT_NOTIFICATION_EVENTS_RETENTION_DAYS
    voice_agent_socket: str = _DEFAULT_VOICE_AGENT_SOCKET
    voice_agent_token: str = ""  # секрет: не логируется, пусто — без заголовка
    voice_agent_timeout_seconds: float = _DEFAULT_VOICE_AGENT_TIMEOUT_SECONDS
    voice_agent_play_timeout_seconds: float = _DEFAULT_VOICE_AGENT_PLAY_TIMEOUT_SECONDS
    voice_notify_enabled: bool = _DEFAULT_VOICE_NOTIFY_ENABLED
    voice_notify_poll_seconds: float = _DEFAULT_VOICE_NOTIFY_POLL_SECONDS
    voice_bluetooth_mac: str = ""  # MAC колонки (нужен хост-агенту и проверке конфига)
    voice_audio_sink: str = ""  # опционально: имя sink PipeWire (пусто — найти bluez)
    voice_tts_model_id: str = _DEFAULT_VOICE_TTS_MODEL_ID
    voice_tts_model_path: str = _DEFAULT_VOICE_TTS_MODEL_PATH
    voice_tts_speaker: str = _DEFAULT_VOICE_TTS_SPEAKER
    voice_tts_sample_rate: int = _DEFAULT_VOICE_TTS_SAMPLE_RATE
    voice_tts_threads: int = _DEFAULT_VOICE_TTS_THREADS
    voice_tts_max_text_length: int = _DEFAULT_VOICE_TTS_MAX_TEXT_LENGTH
    voice_chat_max_text_length: int = _DEFAULT_VOICE_CHAT_MAX_TEXT_LENGTH
    voice_delivery_max_attempts: int = _DEFAULT_VOICE_DELIVERY_MAX_ATTEMPTS
    voice_delivery_max_age_seconds: float = _DEFAULT_VOICE_DELIVERY_MAX_AGE_SECONDS
    voice_chat_max_age_seconds: float = _DEFAULT_VOICE_CHAT_MAX_AGE_SECONDS
    voice_message_retention_days: int = _DEFAULT_VOICE_MESSAGE_RETENTION_DAYS
    voice_max_wav_bytes: int = _DEFAULT_VOICE_MAX_WAV_BYTES
    voice_max_wav_duration_seconds: float = _DEFAULT_VOICE_MAX_WAV_DURATION_SECONDS
    # Голосовой ввод (speech-worker, ADR-0014): по умолчанию выключен.
    speech_enabled: bool = _DEFAULT_SPEECH_ENABLED
    speech_poll_seconds: float = _DEFAULT_SPEECH_POLL_SECONDS
    speech_threads: int = _DEFAULT_SPEECH_THREADS
    speech_brain_mode: Literal["deterministic", "normal"] = _DEFAULT_SPEECH_BRAIN_MODE
    speech_enqueue_voice: bool = _DEFAULT_SPEECH_ENQUEUE_VOICE
    speech_max_attempts: int = _DEFAULT_SPEECH_MAX_ATTEMPTS
    speech_retry_backoff_seconds: float = _DEFAULT_SPEECH_RETRY_BACKOFF_SECONDS
    speech_wake_model_name: str = _DEFAULT_SPEECH_WAKE_MODEL_NAME
    speech_wake_model_path: str = _DEFAULT_SPEECH_WAKE_MODEL_PATH
    speech_wake_mel_model_path: str = _DEFAULT_SPEECH_WAKE_MEL_MODEL_PATH
    speech_wake_embedding_model_path: str = _DEFAULT_SPEECH_WAKE_EMBEDDING_MODEL_PATH
    speech_vad_model_path: str = _DEFAULT_SPEECH_VAD_MODEL_PATH
    speech_stt_model_name: str = _DEFAULT_SPEECH_STT_MODEL_NAME
    speech_stt_model_path: str = _DEFAULT_SPEECH_STT_MODEL_PATH
    speech_stt_model_revision: str = _DEFAULT_SPEECH_STT_MODEL_REVISION
    speech_stt_quantization: str = _DEFAULT_SPEECH_STT_QUANTIZATION
    speech_wake_threshold: float = _DEFAULT_SPEECH_WAKE_THRESHOLD
    speech_vad_threshold: float = _DEFAULT_SPEECH_VAD_THRESHOLD
    speech_vad_preroll_ms: int = _DEFAULT_SPEECH_VAD_PREROLL_MS
    speech_vad_pause_ms: int = _DEFAULT_SPEECH_VAD_PAUSE_MS
    speech_min_speech_ms: int = _DEFAULT_SPEECH_MIN_SPEECH_MS
    speech_max_command_seconds: float = _DEFAULT_SPEECH_MAX_COMMAND_SECONDS
    speech_max_audio_seconds: float = _DEFAULT_SPEECH_MAX_AUDIO_SECONDS
    speech_max_audio_bytes: int = _DEFAULT_SPEECH_MAX_AUDIO_BYTES
    speech_inbox_dir: str = _DEFAULT_SPEECH_INBOX_DIR
    speech_heartbeat_path: str = _DEFAULT_SPEECH_HEARTBEAT_PATH
    speech_retention_days: int = _DEFAULT_SPEECH_RETENTION_DAYS
    speech_audio_source: Literal["inbox", "microphone"] = _DEFAULT_SPEECH_AUDIO_SOURCE
    speech_microphone_source: str = _DEFAULT_SPEECH_MICROPHONE_SOURCE
    speech_microphone_buffer_seconds: int = _DEFAULT_SPEECH_MICROPHONE_BUFFER_SECONDS
    speech_microphone_reconnect_backoff_seconds: float = (
        _DEFAULT_SPEECH_MICROPHONE_RECONNECT_BACKOFF_SECONDS
    )
    speech_microphone_reconnect_max_backoff_seconds: float = (
        _DEFAULT_SPEECH_MICROPHONE_RECONNECT_MAX_BACKOFF_SECONDS
    )
    speech_microphone_gain_db: float = _DEFAULT_SPEECH_MICROPHONE_GAIN_DB
    # Учёт яиц в курятнике (egg-tracker, ADR-0016): по умолчанию выключен.
    egg_tracker_enabled: bool = _DEFAULT_EGG_TRACKER_ENABLED
    egg_camera: str = _DEFAULT_EGG_CAMERA
    egg_zone: str = _DEFAULT_EGG_ZONE
    egg_poll_seconds: float = _DEFAULT_EGG_POLL_SECONDS
    egg_quiet_seconds: float = _DEFAULT_EGG_QUIET_SECONDS
    egg_retry_seconds: float = _DEFAULT_EGG_RETRY_SECONDS
    egg_min_confidence: float = _DEFAULT_EGG_MIN_CONFIDENCE
    egg_max_vision_calls_per_hour: int = _DEFAULT_EGG_MAX_VISION_CALLS_PER_HOUR
    egg_idle_count_hours: float = _DEFAULT_EGG_IDLE_COUNT_HOURS
    egg_night_recount_hour: int = _DEFAULT_EGG_NIGHT_RECOUNT_HOUR
    egg_retention_days: int = _DEFAULT_EGG_RETENTION_DAYS
    egg_photo_max_attempts: int = _DEFAULT_EGG_PHOTO_MAX_ATTEMPTS
    egg_photo_dir: str = _DEFAULT_EGG_PHOTO_DIR
    egg_vision_prompt: str = ""
    egg_vision_crop: tuple[float, float, float, float] | None = _DEFAULT_EGG_VISION_CROP
    egg_vision_max_side: int = _DEFAULT_EGG_VISION_MAX_SIDE

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """Собирает настройки из env (по умолчанию из os.environ).

        Бросает SettingsError с понятным сообщением; сами значения в сообщения не попадают.
        """
        source: Mapping[str, str] = os.environ if env is None else env

        password = source.get("WEBCHAT_PASSWORD", "")
        if len(password) < _MIN_PASSWORD_LENGTH:
            raise SettingsError(
                f"WEBCHAT_PASSWORD обязателен, минимум {_MIN_PASSWORD_LENGTH} символов"
            )

        secret = source.get("WEBCHAT_SESSION_SECRET", "")
        if len(secret) < _MIN_SECRET_LENGTH:
            raise SettingsError(
                f"WEBCHAT_SESSION_SECRET обязателен, минимум {_MIN_SECRET_LENGTH} символов"
            )

        cookie_secure = _parse_bool(
            source.get("WEBCHAT_COOKIE_SECURE", ""), "WEBCHAT_COOKIE_SECURE"
        )
        session_ttl = _parse_int(
            source.get("WEBCHAT_SESSION_TTL_SECONDS", ""),
            _DEFAULT_TTL_SECONDS,
            "WEBCHAT_SESSION_TTL_SECONDS",
        )

        frigate_url = source.get("FRIGATE_URL", "").strip() or _DEFAULT_FRIGATE_URL
        if not frigate_url.startswith(("http://", "https://")):
            raise SettingsError("FRIGATE_URL должен начинаться с http:// или https://")

        frigate_timeout = _parse_float(
            source.get("FRIGATE_TIMEOUT_SECONDS", ""),
            _DEFAULT_FRIGATE_TIMEOUT,
            "FRIGATE_TIMEOUT_SECONDS",
        )

        llm_api_key = source.get("LLM_API_KEY", "").strip()
        if llm_api_key:
            _validate_ascii_secret(llm_api_key, "LLM_API_KEY")
        llm_base_url = source.get("LLM_BASE_URL", "").strip() or _DEFAULT_LLM_BASE_URL
        if not llm_base_url.startswith(("http://", "https://")):
            raise SettingsError("LLM_BASE_URL должен начинаться с http:// или https://")
        llm_model = source.get("LLM_MODEL", "").strip() or _DEFAULT_LLM_MODEL
        llm_timeout = _parse_float(
            source.get("LLM_TIMEOUT_SECONDS", ""),
            _DEFAULT_LLM_TIMEOUT_SECONDS,
            "LLM_TIMEOUT_SECONDS",
        )
        llm_max_tool_rounds = _parse_int_range(
            source.get("LLM_MAX_TOOL_ROUNDS", ""),
            _DEFAULT_LLM_MAX_TOOL_ROUNDS,
            "LLM_MAX_TOOL_ROUNDS",
            _MIN_LLM_TOOL_ROUNDS,
            _MAX_LLM_TOOL_ROUNDS,
        )
        llm_max_tokens = _parse_int_range(
            source.get("LLM_MAX_TOKENS", ""),
            _DEFAULT_LLM_MAX_TOKENS,
            "LLM_MAX_TOKENS",
            _MIN_LLM_MAX_TOKENS,
            _MAX_LLM_MAX_TOKENS,
        )
        llm_system_prompt_extra = _parse_system_prompt_extra(
            source.get("LLM_SYSTEM_PROMPT_EXTRA", "")
        )
        cloud_vision_cameras = _parse_cameras(source.get("CLOUD_VISION_CAMERAS", ""))
        house_timezone = _parse_timezone(source.get("HOUSE_TIMEZONE", ""))

        telegram_bot_token = source.get("TELEGRAM_BOT_TOKEN", "").strip()
        if telegram_bot_token:
            _validate_ascii_secret(telegram_bot_token, "TELEGRAM_BOT_TOKEN")
        telegram_allowed_user_ids = _parse_user_ids(source.get("TELEGRAM_ALLOWED_USER_IDS", ""))
        if telegram_bot_token and not telegram_allowed_user_ids:
            raise SettingsError(
                "TELEGRAM_ALLOWED_USER_IDS: нужно указать хотя бы один id, "
                "если задан TELEGRAM_BOT_TOKEN"
            )
        telegram_proxy_url = source.get("TELEGRAM_PROXY_URL", "").strip()
        if telegram_proxy_url and not telegram_proxy_url.startswith(("http://", "https://")):
            raise SettingsError("TELEGRAM_PROXY_URL должен начинаться с http:// или https://")
        telegram_api_base_url = (
            source.get("TELEGRAM_API_BASE_URL", "").strip() or _DEFAULT_TELEGRAM_API_BASE_URL
        )
        if not telegram_api_base_url.startswith(("http://", "https://")):
            raise SettingsError("TELEGRAM_API_BASE_URL должен начинаться с http:// или https://")
        telegram_poll_timeout = _parse_int_range(
            source.get("TELEGRAM_POLL_TIMEOUT_SECONDS", ""),
            _DEFAULT_TELEGRAM_POLL_TIMEOUT_SECONDS,
            "TELEGRAM_POLL_TIMEOUT_SECONDS",
            _MIN_TELEGRAM_POLL_TIMEOUT_SECONDS,
            _MAX_TELEGRAM_POLL_TIMEOUT_SECONDS,
        )

        postgres_host = source.get("POSTGRES_HOST", "").strip() or _DEFAULT_POSTGRES_HOST
        postgres_port = _parse_int_range(
            source.get("POSTGRES_PORT", ""),
            _DEFAULT_POSTGRES_PORT,
            "POSTGRES_PORT",
            _MIN_POSTGRES_PORT,
            _MAX_POSTGRES_PORT,
        )
        postgres_db = source.get("POSTGRES_DB", "").strip() or _DEFAULT_POSTGRES_DB
        postgres_user = source.get("POSTGRES_USER", "").strip() or _DEFAULT_POSTGRES_USER
        postgres_password = source.get("POSTGRES_PASSWORD", "")
        postgres_command_timeout = _parse_float(
            source.get("POSTGRES_COMMAND_TIMEOUT_SECONDS", ""),
            _DEFAULT_POSTGRES_COMMAND_TIMEOUT_SECONDS,
            "POSTGRES_COMMAND_TIMEOUT_SECONDS",
        )

        frigate_notify_enabled = _parse_bool_or_default_true(
            source.get("FRIGATE_NOTIFY_ENABLED", ""), "FRIGATE_NOTIFY_ENABLED"
        )
        frigate_notify_poll = _parse_float_range(
            source.get("FRIGATE_NOTIFY_POLL_SECONDS", ""),
            _DEFAULT_FRIGATE_NOTIFY_POLL_SECONDS,
            "FRIGATE_NOTIFY_POLL_SECONDS",
            _MIN_FRIGATE_NOTIFY_POLL_SECONDS,
            _MAX_FRIGATE_NOTIFY_POLL_SECONDS,
        )
        frigate_notify_cameras = _parse_word_list(
            source.get("FRIGATE_NOTIFY_CAMERAS", _DEFAULT_FRIGATE_NOTIFY_CAMERAS),
            "FRIGATE_NOTIFY_CAMERAS",
        )
        frigate_notify_labels = _parse_word_list(
            source.get("FRIGATE_NOTIFY_LABELS", _DEFAULT_FRIGATE_NOTIFY_LABELS),
            "FRIGATE_NOTIFY_LABELS",
        )
        frigate_notify_max_event_age = _parse_float_range(
            source.get("FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS", ""),
            _DEFAULT_FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS,
            "FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS",
            _MIN_FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS,
            _MAX_FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS,
        )
        frigate_notify_snapshot_wait = _parse_float_range(
            source.get("FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS", ""),
            _DEFAULT_FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS,
            "FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS",
            _MIN_FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS,
            _MAX_FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS,
        )
        frigate_notify_retention_days = _parse_int_range(
            source.get("FRIGATE_NOTIFY_RETENTION_DAYS", ""),
            _DEFAULT_FRIGATE_NOTIFY_RETENTION_DAYS,
            "FRIGATE_NOTIFY_RETENTION_DAYS",
            _MIN_FRIGATE_NOTIFY_RETENTION_DAYS,
            _MAX_FRIGATE_NOTIFY_RETENTION_DAYS,
        )
        frigate_notify_max_attempts = _parse_int_range(
            source.get("FRIGATE_NOTIFY_MAX_ATTEMPTS", ""),
            _DEFAULT_FRIGATE_NOTIFY_MAX_ATTEMPTS,
            "FRIGATE_NOTIFY_MAX_ATTEMPTS",
            _MIN_FRIGATE_NOTIFY_MAX_ATTEMPTS,
            _MAX_FRIGATE_NOTIFY_MAX_ATTEMPTS,
        )
        frigate_notify_event_max_seconds = _parse_int_range(
            source.get("FRIGATE_NOTIFY_EVENT_MAX_SECONDS", ""),
            _DEFAULT_FRIGATE_NOTIFY_EVENT_MAX_SECONDS,
            "FRIGATE_NOTIFY_EVENT_MAX_SECONDS",
            _MIN_FRIGATE_NOTIFY_EVENT_MAX_SECONDS,
            _MAX_FRIGATE_NOTIFY_EVENT_MAX_SECONDS,
        )
        frigate_notify_video_min_seconds = _parse_float_range(
            source.get("FRIGATE_NOTIFY_VIDEO_MIN_SECONDS", ""),
            _DEFAULT_FRIGATE_NOTIFY_VIDEO_MIN_SECONDS,
            "FRIGATE_NOTIFY_VIDEO_MIN_SECONDS",
            _MIN_FRIGATE_NOTIFY_VIDEO_MIN_SECONDS,
            _MAX_FRIGATE_NOTIFY_VIDEO_MIN_SECONDS,
        )
        frigate_notify_video_delay_seconds = _parse_float_range(
            source.get("FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS", ""),
            _DEFAULT_FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS,
            "FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS",
            _MIN_FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS,
            _MAX_FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS,
        )
        frigate_notify_video_max_bytes = _parse_int_range(
            source.get("FRIGATE_NOTIFY_VIDEO_MAX_BYTES", ""),
            _DEFAULT_FRIGATE_NOTIFY_VIDEO_MAX_BYTES,
            "FRIGATE_NOTIFY_VIDEO_MAX_BYTES",
            _MIN_FRIGATE_NOTIFY_VIDEO_MAX_BYTES,
            _MAX_FRIGATE_NOTIFY_VIDEO_MAX_BYTES,
        )

        vision_scenarios_enabled = _parse_bool_or_default_true(
            source.get("VISION_SCENARIOS_ENABLED", ""), "VISION_SCENARIOS_ENABLED"
        )
        vision_scenarios_poll = _parse_float_range(
            source.get("VISION_SCENARIOS_POLL_SECONDS", ""),
            _DEFAULT_VISION_SCENARIOS_POLL_SECONDS,
            "VISION_SCENARIOS_POLL_SECONDS",
            _MIN_VISION_SCENARIOS_POLL_SECONDS,
            _MAX_VISION_SCENARIOS_POLL_SECONDS,
        )
        vision_scenarios_max_calls = _parse_int_range(
            source.get("VISION_SCENARIOS_MAX_VISION_CALLS_PER_HOUR", ""),
            _DEFAULT_VISION_SCENARIOS_MAX_VISION_CALLS_PER_HOUR,
            "VISION_SCENARIOS_MAX_VISION_CALLS_PER_HOUR",
            _MIN_VISION_SCENARIOS_MAX_VISION_CALLS_PER_HOUR,
            _MAX_VISION_SCENARIOS_MAX_VISION_CALLS_PER_HOUR,
        )
        vision_scenarios_min_confidence = _parse_float_range(
            source.get("VISION_SCENARIOS_MIN_CONFIDENCE", ""),
            _DEFAULT_VISION_SCENARIOS_MIN_CONFIDENCE,
            "VISION_SCENARIOS_MIN_CONFIDENCE",
            0.0,
            1.0,
        )
        vision_scenarios_retention_days = _parse_int_range(
            source.get("VISION_SCENARIOS_RETENTION_DAYS", ""),
            _DEFAULT_VISION_SCENARIOS_RETENTION_DAYS,
            "VISION_SCENARIOS_RETENTION_DAYS",
            _MIN_VISION_SCENARIOS_RETENTION_DAYS,
            _MAX_VISION_SCENARIOS_RETENTION_DAYS,
        )
        vision_scenarios_max_attempts = _parse_int_range(
            source.get("VISION_SCENARIOS_MAX_ATTEMPTS", ""),
            _DEFAULT_VISION_SCENARIOS_MAX_ATTEMPTS,
            "VISION_SCENARIOS_MAX_ATTEMPTS",
            _MIN_VISION_SCENARIOS_MAX_ATTEMPTS,
            _MAX_VISION_SCENARIOS_MAX_ATTEMPTS,
        )
        vision_scenarios_dwell_gap = _parse_float_range(
            source.get("VISION_SCENARIOS_DWELL_GAP_SECONDS", ""),
            _DEFAULT_VISION_SCENARIOS_DWELL_GAP_SECONDS,
            "VISION_SCENARIOS_DWELL_GAP_SECONDS",
            _MIN_VISION_SCENARIOS_DWELL_GAP_SECONDS,
            _MAX_VISION_SCENARIOS_DWELL_GAP_SECONDS,
        )
        vision_scenarios_snapshot_wait = _parse_float_range(
            source.get("VISION_SCENARIOS_SNAPSHOT_WAIT_SECONDS", ""),
            _DEFAULT_VISION_SCENARIOS_SNAPSHOT_WAIT_SECONDS,
            "VISION_SCENARIOS_SNAPSHOT_WAIT_SECONDS",
            _MIN_VISION_SCENARIOS_SNAPSHOT_WAIT_SECONDS,
            _MAX_VISION_SCENARIOS_SNAPSHOT_WAIT_SECONDS,
        )
        debug_log_retention_days = _parse_int_range(
            source.get("DEBUG_LOG_RETENTION_DAYS", ""),
            _DEFAULT_DEBUG_LOG_RETENTION_DAYS,
            "DEBUG_LOG_RETENTION_DAYS",
            _MIN_DEBUG_LOG_RETENTION_DAYS,
            _MAX_DEBUG_LOG_RETENTION_DAYS,
        )
        conversation_retention_days = _parse_int_range(
            source.get("CONVERSATION_RETENTION_DAYS", ""),
            _DEFAULT_CONVERSATION_RETENTION_DAYS,
            "CONVERSATION_RETENTION_DAYS",
            _MIN_CONVERSATION_RETENTION_DAYS,
            _MAX_CONVERSATION_RETENTION_DAYS,
        )
        notification_events_retention_days = _parse_int_range(
            source.get("NOTIFICATION_EVENTS_RETENTION_DAYS", ""),
            _DEFAULT_NOTIFICATION_EVENTS_RETENTION_DAYS,
            "NOTIFICATION_EVENTS_RETENTION_DAYS",
            _MIN_NOTIFICATION_EVENTS_RETENTION_DAYS,
            _MAX_NOTIFICATION_EVENTS_RETENTION_DAYS,
        )

        voice_agent_socket = (
            source.get("VOICE_AGENT_SOCKET", "").strip() or _DEFAULT_VOICE_AGENT_SOCKET
        )
        if not voice_agent_socket.startswith("/") or any(
            ch.isspace() or not ch.isprintable() for ch in voice_agent_socket
        ):
            raise SettingsError(
                "VOICE_AGENT_SOCKET должен быть абсолютным путём к Unix-сокету без пробелов"
            )
        voice_agent_token = source.get("VOICE_AGENT_TOKEN", "").strip()
        if voice_agent_token:
            _validate_ascii_secret(voice_agent_token, "VOICE_AGENT_TOKEN")
        voice_agent_timeout = _parse_float_range(
            source.get("VOICE_AGENT_TIMEOUT_SECONDS", ""),
            _DEFAULT_VOICE_AGENT_TIMEOUT_SECONDS,
            "VOICE_AGENT_TIMEOUT_SECONDS",
            _MIN_VOICE_AGENT_TIMEOUT_SECONDS,
            _MAX_VOICE_AGENT_TIMEOUT_SECONDS,
        )
        voice_agent_play_timeout = _parse_float_range(
            source.get("VOICE_AGENT_PLAY_TIMEOUT_SECONDS", ""),
            _DEFAULT_VOICE_AGENT_PLAY_TIMEOUT_SECONDS,
            "VOICE_AGENT_PLAY_TIMEOUT_SECONDS",
            _MIN_VOICE_AGENT_PLAY_TIMEOUT_SECONDS,
            _MAX_VOICE_AGENT_PLAY_TIMEOUT_SECONDS,
        )

        voice_notify_enabled = _parse_bool(
            source.get("VOICE_NOTIFY_ENABLED", ""), "VOICE_NOTIFY_ENABLED"
        )
        voice_notify_poll = _parse_float_range(
            source.get("VOICE_NOTIFY_POLL_SECONDS", ""),
            _DEFAULT_VOICE_NOTIFY_POLL_SECONDS,
            "VOICE_NOTIFY_POLL_SECONDS",
            _MIN_VOICE_NOTIFY_POLL_SECONDS,
            _MAX_VOICE_NOTIFY_POLL_SECONDS,
        )
        voice_bluetooth_mac = source.get("VOICE_BLUETOOTH_MAC", "").strip()
        if voice_bluetooth_mac:
            if _MAC_RE.fullmatch(voice_bluetooth_mac) is None:
                raise SettingsError("VOICE_BLUETOOTH_MAC должен быть в формате AA:BB:CC:DD:EE:FF")
            voice_bluetooth_mac = voice_bluetooth_mac.upper()
        voice_audio_sink = source.get("VOICE_AUDIO_SINK", "").strip()
        if voice_audio_sink and _SINK_RE.fullmatch(voice_audio_sink) is None:
            raise SettingsError("VOICE_AUDIO_SINK: недопустимое имя sink")
        voice_tts_model_id = (
            source.get("VOICE_TTS_MODEL_ID", "").strip() or _DEFAULT_VOICE_TTS_MODEL_ID
        )
        if _MODEL_ID_RE.fullmatch(voice_tts_model_id) is None:
            raise SettingsError("VOICE_TTS_MODEL_ID: недопустимый идентификатор модели")
        voice_tts_model_path = (
            source.get("VOICE_TTS_MODEL_PATH", "").strip() or _DEFAULT_VOICE_TTS_MODEL_PATH
        )
        if not voice_tts_model_path.startswith("/") or any(
            ch.isspace() or not ch.isprintable() for ch in voice_tts_model_path
        ):
            raise SettingsError("VOICE_TTS_MODEL_PATH должен быть абсолютным путём без пробелов")
        voice_tts_speaker = (
            source.get("VOICE_TTS_SPEAKER", "").strip() or _DEFAULT_VOICE_TTS_SPEAKER
        )
        if _SPEAKER_RE.fullmatch(voice_tts_speaker) is None:
            raise SettingsError("VOICE_TTS_SPEAKER: недопустимый идентификатор голоса")
        voice_tts_sample_rate = _parse_int_range(
            source.get("VOICE_TTS_SAMPLE_RATE", ""),
            _DEFAULT_VOICE_TTS_SAMPLE_RATE,
            "VOICE_TTS_SAMPLE_RATE",
            min(VOICE_TTS_SAMPLE_RATES),
            max(VOICE_TTS_SAMPLE_RATES),
        )
        if voice_tts_sample_rate not in VOICE_TTS_SAMPLE_RATES:
            raise SettingsError("VOICE_TTS_SAMPLE_RATE должен быть одним из: 8000, 24000, 48000")
        voice_tts_threads = _parse_int_range(
            source.get("VOICE_TTS_THREADS", ""),
            _DEFAULT_VOICE_TTS_THREADS,
            "VOICE_TTS_THREADS",
            _MIN_VOICE_TTS_THREADS,
            _MAX_VOICE_TTS_THREADS,
        )
        voice_tts_max_text_length = _parse_int_range(
            source.get("VOICE_TTS_MAX_TEXT_LENGTH", ""),
            _DEFAULT_VOICE_TTS_MAX_TEXT_LENGTH,
            "VOICE_TTS_MAX_TEXT_LENGTH",
            _MIN_VOICE_TTS_MAX_TEXT_LENGTH,
            _MAX_VOICE_TTS_MAX_TEXT_LENGTH,
        )
        voice_chat_max_text_length = _parse_int_range(
            source.get("VOICE_CHAT_MAX_TEXT_LENGTH", ""),
            _DEFAULT_VOICE_CHAT_MAX_TEXT_LENGTH,
            "VOICE_CHAT_MAX_TEXT_LENGTH",
            _MIN_VOICE_CHAT_MAX_TEXT_LENGTH,
            _MAX_VOICE_CHAT_MAX_TEXT_LENGTH,
        )
        voice_delivery_max_attempts = _parse_int_range(
            source.get("VOICE_DELIVERY_MAX_ATTEMPTS", ""),
            _DEFAULT_VOICE_DELIVERY_MAX_ATTEMPTS,
            "VOICE_DELIVERY_MAX_ATTEMPTS",
            _MIN_VOICE_DELIVERY_MAX_ATTEMPTS,
            _MAX_VOICE_DELIVERY_MAX_ATTEMPTS,
        )
        voice_delivery_max_age = _parse_float_range(
            source.get("VOICE_DELIVERY_MAX_AGE_SECONDS", ""),
            _DEFAULT_VOICE_DELIVERY_MAX_AGE_SECONDS,
            "VOICE_DELIVERY_MAX_AGE_SECONDS",
            _MIN_VOICE_DELIVERY_MAX_AGE_SECONDS,
            _MAX_VOICE_DELIVERY_MAX_AGE_SECONDS,
        )
        voice_chat_max_age = _parse_float_range(
            source.get("VOICE_CHAT_MAX_AGE_SECONDS", ""),
            _DEFAULT_VOICE_CHAT_MAX_AGE_SECONDS,
            "VOICE_CHAT_MAX_AGE_SECONDS",
            _MIN_VOICE_CHAT_MAX_AGE_SECONDS,
            _MAX_VOICE_CHAT_MAX_AGE_SECONDS,
        )
        voice_message_retention_days = _parse_int_range(
            source.get("VOICE_MESSAGE_RETENTION_DAYS", ""),
            _DEFAULT_VOICE_MESSAGE_RETENTION_DAYS,
            "VOICE_MESSAGE_RETENTION_DAYS",
            _MIN_VOICE_MESSAGE_RETENTION_DAYS,
            _MAX_VOICE_MESSAGE_RETENTION_DAYS,
        )
        voice_max_wav_bytes = _parse_int_range(
            source.get("VOICE_MAX_WAV_BYTES", ""),
            _DEFAULT_VOICE_MAX_WAV_BYTES,
            "VOICE_MAX_WAV_BYTES",
            _MIN_VOICE_MAX_WAV_BYTES,
            _MAX_VOICE_MAX_WAV_BYTES,
        )
        voice_max_wav_duration = _parse_float_range(
            source.get("VOICE_MAX_WAV_DURATION_SECONDS", ""),
            _DEFAULT_VOICE_MAX_WAV_DURATION_SECONDS,
            "VOICE_MAX_WAV_DURATION_SECONDS",
            _MIN_VOICE_MAX_WAV_DURATION_SECONDS,
            _MAX_VOICE_MAX_WAV_DURATION_SECONDS,
        )

        speech_enabled = _parse_bool(source.get("SPEECH_ENABLED", ""), "SPEECH_ENABLED")
        speech_poll = _parse_float_range(
            source.get("SPEECH_POLL_SECONDS", ""),
            _DEFAULT_SPEECH_POLL_SECONDS,
            "SPEECH_POLL_SECONDS",
            _MIN_SPEECH_POLL_SECONDS,
            _MAX_SPEECH_POLL_SECONDS,
        )
        speech_threads = _parse_int_range(
            source.get("SPEECH_THREADS", ""),
            _DEFAULT_SPEECH_THREADS,
            "SPEECH_THREADS",
            _MIN_SPEECH_THREADS,
            _MAX_SPEECH_THREADS,
        )
        speech_brain_mode_raw = (
            source.get("SPEECH_BRAIN_MODE", "").strip() or _DEFAULT_SPEECH_BRAIN_MODE
        )
        if speech_brain_mode_raw not in _SPEECH_BRAIN_MODES:
            raise SettingsError("SPEECH_BRAIN_MODE должен быть deterministic или normal")
        speech_brain_mode: Literal["deterministic", "normal"] = (
            "deterministic" if speech_brain_mode_raw == "deterministic" else "normal"
        )
        speech_enqueue_voice = _parse_bool(
            source.get("SPEECH_ENQUEUE_VOICE", ""), "SPEECH_ENQUEUE_VOICE"
        )
        speech_max_attempts = _parse_int_range(
            source.get("SPEECH_MAX_ATTEMPTS", ""),
            _DEFAULT_SPEECH_MAX_ATTEMPTS,
            "SPEECH_MAX_ATTEMPTS",
            _MIN_SPEECH_MAX_ATTEMPTS,
            _MAX_SPEECH_MAX_ATTEMPTS,
        )
        speech_retry_backoff = _parse_float_range(
            source.get("SPEECH_RETRY_BACKOFF_SECONDS", ""),
            _DEFAULT_SPEECH_RETRY_BACKOFF_SECONDS,
            "SPEECH_RETRY_BACKOFF_SECONDS",
            _MIN_SPEECH_RETRY_BACKOFF_SECONDS,
            _MAX_SPEECH_RETRY_BACKOFF_SECONDS,
        )
        speech_wake_model_name = (
            source.get("SPEECH_WAKE_MODEL_NAME", "").strip() or _DEFAULT_SPEECH_WAKE_MODEL_NAME
        )
        if _SPEECH_MODEL_NAME_RE.fullmatch(speech_wake_model_name) is None:
            raise SettingsError("SPEECH_WAKE_MODEL_NAME: недопустимое имя модели")
        speech_wake_model_path = _parse_abs_path(
            source.get("SPEECH_WAKE_MODEL_PATH", ""),
            _DEFAULT_SPEECH_WAKE_MODEL_PATH,
            "SPEECH_WAKE_MODEL_PATH",
        )
        speech_wake_mel_model_path = _parse_abs_path(
            source.get("SPEECH_WAKE_MEL_MODEL_PATH", ""),
            _DEFAULT_SPEECH_WAKE_MEL_MODEL_PATH,
            "SPEECH_WAKE_MEL_MODEL_PATH",
        )
        speech_wake_embedding_model_path = _parse_abs_path(
            source.get("SPEECH_WAKE_EMBEDDING_MODEL_PATH", ""),
            _DEFAULT_SPEECH_WAKE_EMBEDDING_MODEL_PATH,
            "SPEECH_WAKE_EMBEDDING_MODEL_PATH",
        )
        speech_vad_model_path = _parse_abs_path(
            source.get("SPEECH_VAD_MODEL_PATH", ""),
            _DEFAULT_SPEECH_VAD_MODEL_PATH,
            "SPEECH_VAD_MODEL_PATH",
        )
        speech_stt_model_name = (
            source.get("SPEECH_STT_MODEL_NAME", "").strip() or _DEFAULT_SPEECH_STT_MODEL_NAME
        )
        if _SPEECH_MODEL_NAME_RE.fullmatch(speech_stt_model_name) is None:
            raise SettingsError("SPEECH_STT_MODEL_NAME: недопустимое имя модели")
        speech_stt_model_path = _parse_abs_path(
            source.get("SPEECH_STT_MODEL_PATH", ""),
            _DEFAULT_SPEECH_STT_MODEL_PATH,
            "SPEECH_STT_MODEL_PATH",
        )
        speech_stt_model_revision = (
            source.get("SPEECH_STT_MODEL_REVISION", "").strip()
            or _DEFAULT_SPEECH_STT_MODEL_REVISION
        )
        if _SPEECH_REVISION_RE.fullmatch(speech_stt_model_revision) is None:
            raise SettingsError("SPEECH_STT_MODEL_REVISION: недопустимая ревизия модели")
        speech_stt_quantization = (
            source.get("SPEECH_STT_QUANTIZATION", "").strip() or _DEFAULT_SPEECH_STT_QUANTIZATION
        )
        if _SPEECH_QUANTIZATION_RE.fullmatch(speech_stt_quantization) is None:
            raise SettingsError("SPEECH_STT_QUANTIZATION: недопустимая квантизация")
        speech_wake_threshold = _parse_float_range(
            source.get("SPEECH_WAKE_THRESHOLD", ""),
            _DEFAULT_SPEECH_WAKE_THRESHOLD,
            "SPEECH_WAKE_THRESHOLD",
            0.0,
            1.0,
        )
        speech_vad_threshold = _parse_float_range(
            source.get("SPEECH_VAD_THRESHOLD", ""),
            _DEFAULT_SPEECH_VAD_THRESHOLD,
            "SPEECH_VAD_THRESHOLD",
            0.0,
            1.0,
        )
        speech_vad_preroll_ms = _parse_int_range(
            source.get("SPEECH_VAD_PREROLL_MS", ""),
            _DEFAULT_SPEECH_VAD_PREROLL_MS,
            "SPEECH_VAD_PREROLL_MS",
            _MIN_SPEECH_VAD_PREROLL_MS,
            _MAX_SPEECH_VAD_PREROLL_MS,
        )
        speech_vad_pause_ms = _parse_int_range(
            source.get("SPEECH_VAD_PAUSE_MS", ""),
            _DEFAULT_SPEECH_VAD_PAUSE_MS,
            "SPEECH_VAD_PAUSE_MS",
            _MIN_SPEECH_VAD_PAUSE_MS,
            _MAX_SPEECH_VAD_PAUSE_MS,
        )
        speech_min_speech_ms = _parse_int_range(
            source.get("SPEECH_MIN_SPEECH_MS", ""),
            _DEFAULT_SPEECH_MIN_SPEECH_MS,
            "SPEECH_MIN_SPEECH_MS",
            _MIN_SPEECH_MIN_SPEECH_MS,
            _MAX_SPEECH_MIN_SPEECH_MS,
        )
        speech_max_command_seconds = _parse_float_range(
            source.get("SPEECH_MAX_COMMAND_SECONDS", ""),
            _DEFAULT_SPEECH_MAX_COMMAND_SECONDS,
            "SPEECH_MAX_COMMAND_SECONDS",
            _MIN_SPEECH_MAX_COMMAND_SECONDS,
            _MAX_SPEECH_MAX_COMMAND_SECONDS,
        )
        speech_max_audio_seconds = _parse_float_range(
            source.get("SPEECH_MAX_AUDIO_SECONDS", ""),
            _DEFAULT_SPEECH_MAX_AUDIO_SECONDS,
            "SPEECH_MAX_AUDIO_SECONDS",
            _MIN_SPEECH_MAX_AUDIO_SECONDS,
            _MAX_SPEECH_MAX_AUDIO_SECONDS,
        )
        speech_max_audio_bytes = _parse_int_range(
            source.get("SPEECH_MAX_AUDIO_BYTES", ""),
            _DEFAULT_SPEECH_MAX_AUDIO_BYTES,
            "SPEECH_MAX_AUDIO_BYTES",
            _MIN_SPEECH_MAX_AUDIO_BYTES,
            _MAX_SPEECH_MAX_AUDIO_BYTES,
        )
        speech_inbox_dir = _parse_abs_path(
            source.get("SPEECH_INBOX_DIR", ""),
            _DEFAULT_SPEECH_INBOX_DIR,
            "SPEECH_INBOX_DIR",
        )
        speech_heartbeat_path = _parse_abs_path(
            source.get("SPEECH_HEARTBEAT_PATH", ""),
            _DEFAULT_SPEECH_HEARTBEAT_PATH,
            "SPEECH_HEARTBEAT_PATH",
        )
        speech_retention_days = _parse_int_range(
            source.get("SPEECH_RETENTION_DAYS", ""),
            _DEFAULT_SPEECH_RETENTION_DAYS,
            "SPEECH_RETENTION_DAYS",
            _MIN_SPEECH_RETENTION_DAYS,
            _MAX_SPEECH_RETENTION_DAYS,
        )
        speech_audio_source_raw = (
            source.get("SPEECH_AUDIO_SOURCE", "").strip().lower() or _DEFAULT_SPEECH_AUDIO_SOURCE
        )
        if speech_audio_source_raw not in _SPEECH_AUDIO_SOURCES:
            raise SettingsError("SPEECH_AUDIO_SOURCE должен быть inbox или microphone")
        speech_audio_source: Literal["inbox", "microphone"] = (
            "inbox" if speech_audio_source_raw == "inbox" else "microphone"
        )
        speech_microphone_source = (
            source.get("SPEECH_MICROPHONE_SOURCE", "").strip() or _DEFAULT_SPEECH_MICROPHONE_SOURCE
        )
        if _SPEECH_MICROPHONE_SOURCE_RE.fullmatch(speech_microphone_source) is None:
            raise SettingsError("SPEECH_MICROPHONE_SOURCE: недопустимое имя Pulse-источника")
        speech_microphone_buffer_seconds = _parse_int_range(
            source.get("SPEECH_MICROPHONE_BUFFER_SECONDS", ""),
            _DEFAULT_SPEECH_MICROPHONE_BUFFER_SECONDS,
            "SPEECH_MICROPHONE_BUFFER_SECONDS",
            _MIN_SPEECH_MICROPHONE_BUFFER_SECONDS,
            _MAX_SPEECH_MICROPHONE_BUFFER_SECONDS,
        )
        speech_microphone_reconnect_backoff = _parse_float_range(
            source.get("SPEECH_MICROPHONE_RECONNECT_BACKOFF_SECONDS", ""),
            _DEFAULT_SPEECH_MICROPHONE_RECONNECT_BACKOFF_SECONDS,
            "SPEECH_MICROPHONE_RECONNECT_BACKOFF_SECONDS",
            _MIN_SPEECH_MICROPHONE_RECONNECT_BACKOFF_SECONDS,
            _MAX_SPEECH_MICROPHONE_RECONNECT_BACKOFF_SECONDS,
        )
        speech_microphone_reconnect_max_backoff = _parse_float_range(
            source.get("SPEECH_MICROPHONE_RECONNECT_MAX_BACKOFF_SECONDS", ""),
            _DEFAULT_SPEECH_MICROPHONE_RECONNECT_MAX_BACKOFF_SECONDS,
            "SPEECH_MICROPHONE_RECONNECT_MAX_BACKOFF_SECONDS",
            _MIN_SPEECH_MICROPHONE_RECONNECT_MAX_BACKOFF_SECONDS,
            _MAX_SPEECH_MICROPHONE_RECONNECT_MAX_BACKOFF_SECONDS,
        )
        if speech_microphone_reconnect_max_backoff < speech_microphone_reconnect_backoff:
            raise SettingsError(
                "SPEECH_MICROPHONE_RECONNECT_MAX_BACKOFF_SECONDS должен быть не меньше "
                "SPEECH_MICROPHONE_RECONNECT_BACKOFF_SECONDS"
            )
        speech_microphone_gain_db = _parse_float_range(
            source.get("SPEECH_MICROPHONE_GAIN_DB", ""),
            _DEFAULT_SPEECH_MICROPHONE_GAIN_DB,
            "SPEECH_MICROPHONE_GAIN_DB",
            _MIN_SPEECH_MICROPHONE_GAIN_DB,
            _MAX_SPEECH_MICROPHONE_GAIN_DB,
        )
        egg_tracker_enabled = _parse_bool(
            source.get("EGG_TRACKER_ENABLED", ""), "EGG_TRACKER_ENABLED"
        )
        egg_camera = source.get("EGG_CAMERA", "").strip() or _DEFAULT_EGG_CAMERA
        if egg_camera not in _KNOWN_CAMERAS:
            known = ", ".join(sorted(_KNOWN_CAMERAS))
            raise SettingsError(
                f"EGG_CAMERA: неизвестная камера {egg_camera!r} (допустимо: {known})"
            )
        egg_zone = source.get("EGG_ZONE", "").strip() or _DEFAULT_EGG_ZONE
        if _EGG_ZONE_RE.fullmatch(egg_zone) is None:
            raise SettingsError("EGG_ZONE: недопустимый формат зоны (1..64, [A-Za-z0-9_-])")
        egg_poll_seconds = _parse_float_range(
            source.get("EGG_POLL_SECONDS", ""),
            _DEFAULT_EGG_POLL_SECONDS,
            "EGG_POLL_SECONDS",
            _MIN_EGG_POLL_SECONDS,
            _MAX_EGG_POLL_SECONDS,
        )
        egg_quiet_seconds = _parse_float_nonnegative(
            source.get("EGG_QUIET_SECONDS", ""),
            _DEFAULT_EGG_QUIET_SECONDS,
            "EGG_QUIET_SECONDS",
        )
        egg_retry_seconds = _parse_float_positive(
            source.get("EGG_RETRY_SECONDS", ""),
            _DEFAULT_EGG_RETRY_SECONDS,
            "EGG_RETRY_SECONDS",
        )
        egg_min_confidence = _parse_float_range(
            source.get("EGG_MIN_CONFIDENCE", ""),
            _DEFAULT_EGG_MIN_CONFIDENCE,
            "EGG_MIN_CONFIDENCE",
            0.0,
            1.0,
        )
        egg_max_vision_calls = _parse_int_range(
            source.get("EGG_MAX_VISION_CALLS_PER_HOUR", ""),
            _DEFAULT_EGG_MAX_VISION_CALLS_PER_HOUR,
            "EGG_MAX_VISION_CALLS_PER_HOUR",
            _MIN_EGG_MAX_VISION_CALLS_PER_HOUR,
            _MAX_EGG_MAX_VISION_CALLS_PER_HOUR,
        )
        egg_idle_count_hours = _parse_float_positive(
            source.get("EGG_IDLE_COUNT_HOURS", ""),
            _DEFAULT_EGG_IDLE_COUNT_HOURS,
            "EGG_IDLE_COUNT_HOURS",
        )
        egg_night_recount_hour = _parse_int_range_zero(
            source.get("EGG_NIGHT_RECOUNT_HOUR", ""),
            _DEFAULT_EGG_NIGHT_RECOUNT_HOUR,
            "EGG_NIGHT_RECOUNT_HOUR",
            0,
            23,
        )
        egg_retention_days = _parse_int_range(
            source.get("EGG_RETENTION_DAYS", ""),
            _DEFAULT_EGG_RETENTION_DAYS,
            "EGG_RETENTION_DAYS",
            _MIN_EGG_RETENTION_DAYS,
            _MAX_EGG_RETENTION_DAYS,
        )
        egg_photo_max_attempts = _parse_int_range(
            source.get("EGG_PHOTO_MAX_ATTEMPTS", ""),
            _DEFAULT_EGG_PHOTO_MAX_ATTEMPTS,
            "EGG_PHOTO_MAX_ATTEMPTS",
            _MIN_EGG_PHOTO_MAX_ATTEMPTS,
            _MAX_EGG_PHOTO_MAX_ATTEMPTS,
        )
        egg_photo_dir = _parse_abs_path(
            source.get("EGG_PHOTO_DIR", ""),
            _DEFAULT_EGG_PHOTO_DIR,
            "EGG_PHOTO_DIR",
        )
        egg_vision_prompt = _parse_prompt_text(
            source.get("EGG_VISION_PROMPT", ""),
            "EGG_VISION_PROMPT",
            _MAX_EGG_VISION_PROMPT_LENGTH,
        )
        if "EGG_VISION_CROP" in source:
            egg_vision_crop = _parse_vision_crop(source["EGG_VISION_CROP"])
        else:
            egg_vision_crop = _DEFAULT_EGG_VISION_CROP
        egg_vision_max_side = _parse_int_range(
            source.get("EGG_VISION_MAX_SIDE", ""),
            _DEFAULT_EGG_VISION_MAX_SIDE,
            "EGG_VISION_MAX_SIDE",
            _MIN_EGG_VISION_MAX_SIDE,
            _MAX_EGG_VISION_MAX_SIDE,
        )
        if egg_tracker_enabled and egg_camera not in cloud_vision_cameras:
            raise SettingsError(
                "EGG_CAMERA должна входить в CLOUD_VISION_CAMERAS при EGG_TRACKER_ENABLED=true"
            )
        if voice_notify_enabled:
            if not voice_agent_token:
                raise SettingsError("VOICE_AGENT_TOKEN обязателен при VOICE_NOTIFY_ENABLED=true")
            if not voice_bluetooth_mac:
                raise SettingsError("VOICE_BLUETOOTH_MAC обязателен при VOICE_NOTIFY_ENABLED=true")

        return cls(
            webchat_password=password,
            webchat_session_secret=secret,
            cookie_secure=cookie_secure,
            session_ttl_seconds=session_ttl,
            frigate_url=frigate_url,
            frigate_timeout_seconds=frigate_timeout,
            llm_api_key=llm_api_key,
            llm_base_url=llm_base_url,
            llm_model=llm_model,
            llm_timeout_seconds=llm_timeout,
            llm_max_tool_rounds=llm_max_tool_rounds,
            llm_max_tokens=llm_max_tokens,
            llm_system_prompt_extra=llm_system_prompt_extra,
            cloud_vision_cameras=cloud_vision_cameras,
            house_timezone=house_timezone,
            telegram_bot_token=telegram_bot_token,
            telegram_allowed_user_ids=telegram_allowed_user_ids,
            telegram_proxy_url=telegram_proxy_url,
            telegram_api_base_url=telegram_api_base_url,
            telegram_poll_timeout_seconds=telegram_poll_timeout,
            postgres_host=postgres_host,
            postgres_port=postgres_port,
            postgres_db=postgres_db,
            postgres_user=postgres_user,
            postgres_password=postgres_password,
            postgres_command_timeout_seconds=postgres_command_timeout,
            frigate_notify_enabled=frigate_notify_enabled,
            frigate_notify_poll_seconds=frigate_notify_poll,
            frigate_notify_cameras=frigate_notify_cameras,
            frigate_notify_labels=frigate_notify_labels,
            frigate_notify_max_event_age_seconds=frigate_notify_max_event_age,
            frigate_notify_snapshot_wait_seconds=frigate_notify_snapshot_wait,
            frigate_notify_retention_days=frigate_notify_retention_days,
            frigate_notify_max_attempts=frigate_notify_max_attempts,
            frigate_notify_event_max_seconds=frigate_notify_event_max_seconds,
            frigate_notify_video_min_seconds=frigate_notify_video_min_seconds,
            frigate_notify_video_delay_seconds=frigate_notify_video_delay_seconds,
            frigate_notify_video_max_bytes=frigate_notify_video_max_bytes,
            vision_scenarios_enabled=vision_scenarios_enabled,
            vision_scenarios_poll_seconds=vision_scenarios_poll,
            vision_scenarios_max_vision_calls_per_hour=vision_scenarios_max_calls,
            vision_scenarios_min_confidence=vision_scenarios_min_confidence,
            vision_scenarios_retention_days=vision_scenarios_retention_days,
            vision_scenarios_max_attempts=vision_scenarios_max_attempts,
            vision_scenarios_dwell_gap_seconds=vision_scenarios_dwell_gap,
            vision_scenarios_snapshot_wait_seconds=vision_scenarios_snapshot_wait,
            debug_log_retention_days=debug_log_retention_days,
            conversation_retention_days=conversation_retention_days,
            notification_events_retention_days=notification_events_retention_days,
            voice_agent_socket=voice_agent_socket,
            voice_agent_token=voice_agent_token,
            voice_agent_timeout_seconds=voice_agent_timeout,
            voice_agent_play_timeout_seconds=voice_agent_play_timeout,
            voice_notify_enabled=voice_notify_enabled,
            voice_notify_poll_seconds=voice_notify_poll,
            voice_bluetooth_mac=voice_bluetooth_mac,
            voice_audio_sink=voice_audio_sink,
            voice_tts_model_id=voice_tts_model_id,
            voice_tts_model_path=voice_tts_model_path,
            voice_tts_speaker=voice_tts_speaker,
            voice_tts_sample_rate=voice_tts_sample_rate,
            voice_tts_threads=voice_tts_threads,
            voice_tts_max_text_length=voice_tts_max_text_length,
            voice_chat_max_text_length=voice_chat_max_text_length,
            voice_delivery_max_attempts=voice_delivery_max_attempts,
            voice_delivery_max_age_seconds=voice_delivery_max_age,
            voice_chat_max_age_seconds=voice_chat_max_age,
            voice_message_retention_days=voice_message_retention_days,
            voice_max_wav_bytes=voice_max_wav_bytes,
            voice_max_wav_duration_seconds=voice_max_wav_duration,
            speech_enabled=speech_enabled,
            speech_poll_seconds=speech_poll,
            speech_threads=speech_threads,
            speech_brain_mode=speech_brain_mode,
            speech_enqueue_voice=speech_enqueue_voice,
            speech_max_attempts=speech_max_attempts,
            speech_retry_backoff_seconds=speech_retry_backoff,
            speech_wake_model_name=speech_wake_model_name,
            speech_wake_model_path=speech_wake_model_path,
            speech_wake_mel_model_path=speech_wake_mel_model_path,
            speech_wake_embedding_model_path=speech_wake_embedding_model_path,
            speech_vad_model_path=speech_vad_model_path,
            speech_stt_model_name=speech_stt_model_name,
            speech_stt_model_path=speech_stt_model_path,
            speech_stt_model_revision=speech_stt_model_revision,
            speech_stt_quantization=speech_stt_quantization,
            speech_wake_threshold=speech_wake_threshold,
            speech_vad_threshold=speech_vad_threshold,
            speech_vad_preroll_ms=speech_vad_preroll_ms,
            speech_vad_pause_ms=speech_vad_pause_ms,
            speech_min_speech_ms=speech_min_speech_ms,
            speech_max_command_seconds=speech_max_command_seconds,
            speech_max_audio_seconds=speech_max_audio_seconds,
            speech_max_audio_bytes=speech_max_audio_bytes,
            speech_inbox_dir=speech_inbox_dir,
            speech_heartbeat_path=speech_heartbeat_path,
            speech_retention_days=speech_retention_days,
            speech_audio_source=speech_audio_source,
            speech_microphone_source=speech_microphone_source,
            speech_microphone_buffer_seconds=speech_microphone_buffer_seconds,
            speech_microphone_reconnect_backoff_seconds=(speech_microphone_reconnect_backoff),
            speech_microphone_reconnect_max_backoff_seconds=(
                speech_microphone_reconnect_max_backoff
            ),
            speech_microphone_gain_db=speech_microphone_gain_db,
            egg_tracker_enabled=egg_tracker_enabled,
            egg_camera=egg_camera,
            egg_zone=egg_zone,
            egg_poll_seconds=egg_poll_seconds,
            egg_quiet_seconds=egg_quiet_seconds,
            egg_retry_seconds=egg_retry_seconds,
            egg_min_confidence=egg_min_confidence,
            egg_max_vision_calls_per_hour=egg_max_vision_calls,
            egg_idle_count_hours=egg_idle_count_hours,
            egg_night_recount_hour=egg_night_recount_hour,
            egg_retention_days=egg_retention_days,
            egg_photo_max_attempts=egg_photo_max_attempts,
            egg_photo_dir=egg_photo_dir,
            egg_vision_prompt=egg_vision_prompt,
            egg_vision_crop=egg_vision_crop,
            egg_vision_max_side=egg_vision_max_side,
        )


def _parse_abs_path(raw: str, default: str, name: str) -> str:
    """Абсолютный POSIX-путь без пробелов/управляющих символов (дефолт при пустом)."""
    value = raw.strip() or default
    if not value.startswith("/") or any(ch.isspace() or not ch.isprintable() for ch in value):
        raise SettingsError(f"{name} должен быть абсолютным путём без пробелов")
    return value


def _parse_bool(raw: str, name: str) -> bool:
    lowered = raw.strip().lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    raise SettingsError(f"{name} должен быть bool-значением (true/false)")


def _parse_bool_or_default_true(raw: str, name: str) -> bool:
    """Bool, который по умолчанию (переменная не задана) включён."""
    if not raw.strip():
        return True
    return _parse_bool(raw, name)


def _parse_int(raw: str, default: int, name: str) -> int:
    stripped = raw.strip()
    if not stripped:
        return default
    try:
        value = int(stripped)
    except ValueError as exc:
        raise SettingsError(f"{name} должен быть целым числом") from exc
    if value <= 0:
        raise SettingsError(f"{name} должен быть положительным")
    return value


def _parse_int_range(raw: str, default: int, name: str, minimum: int, maximum: int) -> int:
    value = _parse_int(raw, default, name)
    if not minimum <= value <= maximum:
        raise SettingsError(f"{name} должен быть в диапазоне от {minimum} до {maximum}")
    return value


def _parse_int_range_zero(raw: str, default: int, name: str, minimum: int, maximum: int) -> int:
    """Целое из диапазона, допускающего ноль (например, час 0..23)."""
    stripped = raw.strip()
    if not stripped:
        value = default
    else:
        try:
            value = int(stripped)
        except ValueError as exc:
            raise SettingsError(f"{name} должен быть целым числом") from exc
    if not minimum <= value <= maximum:
        raise SettingsError(f"{name} должен быть в диапазоне от {minimum} до {maximum}")
    return value


def _parse_prompt_text(raw: str, name: str, max_length: int) -> str:
    """Текст промпта: trim по краям, внутренние \\n/\\t сохраняются; пусто — пусто.

    Текст значения в сообщение об ошибке не попадает.
    """
    if any(ch == "\x00" or (ch not in ("\n", "\t") and not ch.isprintable()) for ch in raw):
        raise SettingsError(
            f"{name}: недопустимые управляющие символы (кроме переводов строки и табуляции)"
        )
    value = raw.strip()
    if not value:
        return ""
    if len(value) > max_length:
        raise SettingsError(f"{name}: не более {max_length} символов")
    return value


def _parse_vision_crop(raw: str) -> tuple[float, float, float, float] | None:
    """Относительный прямоугольник кропа x1,y1,x2,y2 (доли 0..1); пусто — None."""
    stripped = raw.strip()
    if not stripped:
        return None
    parts = [part.strip() for part in stripped.split(",")]
    if len(parts) != 4:
        raise SettingsError("EGG_VISION_CROP: нужно 4 числа x1,y1,x2,y2 через запятую")
    coords: list[float] = []
    for part in parts:
        try:
            value = float(part)
        except ValueError as exc:
            raise SettingsError("EGG_VISION_CROP: нужно 4 числа x1,y1,x2,y2 через запятую") from exc
        if not math.isfinite(value):
            raise SettingsError("EGG_VISION_CROP: координаты должны быть конечными числами")
        if not 0.0 <= value <= 1.0:
            raise SettingsError("EGG_VISION_CROP: координаты должны быть в диапазоне 0..1")
        coords.append(value)
    x1, y1, x2, y2 = coords
    if x2 <= x1 or y2 <= y1:
        raise SettingsError("EGG_VISION_CROP: требуется x1 < x2 и y1 < y2")
    # Локальный импорт: config -> egg_vision_image -> image_crop -> scenarios -> db -> config.
    from ai_house.egg_vision_image import MIN_VISION_CROP_SIDE

    if x2 - x1 < MIN_VISION_CROP_SIDE or y2 - y1 < MIN_VISION_CROP_SIDE:
        raise SettingsError(
            f"EGG_VISION_CROP: область слишком мала (минимум {MIN_VISION_CROP_SIDE} "
            "по каждой стороне)"
        )
    return (x1, y1, x2, y2)


def _parse_system_prompt_extra(raw: str) -> str:
    """Дополнение к системному промпту: trim по краям, внутренние \\n/\\t сохраняются.

    Пусто — без дополнения. Текст значения в сообщение об ошибке не попадает.
    """
    return _parse_prompt_text(raw, "LLM_SYSTEM_PROMPT_EXTRA", _MAX_LLM_SYSTEM_PROMPT_EXTRA_LENGTH)


def _parse_cameras(raw: str) -> frozenset[str]:
    """Камеры через запятую; пусто — пустое множество (кадры в облако не отправляются)."""
    cameras: frozenset[str] = frozenset()
    for item in raw.split(","):
        name = item.strip()
        if not name:
            continue
        if name not in _KNOWN_CAMERAS:
            known = ", ".join(sorted(_KNOWN_CAMERAS))
            raise SettingsError(
                f"CLOUD_VISION_CAMERAS: неизвестная камера {name!r} (допустимо: {known})"
            )
        cameras = cameras | {name}
    return cameras


def _parse_word_list(raw: str, name: str) -> tuple[str, ...]:
    """Список слов через запятую: lowercase/trim, без дубликатов, в порядке появления.

    Пустой список (переменная задана, но пуста) — ошибка: пустой список
    означал бы «не уведомлять ничего» из-за опечатки в конфигурации.
    """
    items: list[str] = []
    for item in raw.split(","):
        value = item.strip().lower()
        if not value:
            continue
        if value not in items:
            items.append(value)
    if not items:
        raise SettingsError(f"{name}: укажите хотя бы одно значение через запятую")
    return tuple(items)


def _parse_timezone(raw: str) -> ZoneInfo:
    name = raw.strip() or _DEFAULT_HOUSE_TIMEZONE
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise SettingsError(f"HOUSE_TIMEZONE: неизвестный часовой пояс {name!r}") from exc


def _validate_ascii_secret(value: str, name: str) -> None:
    """Секрет-токен: только печатаемые ASCII, без пробелов и управляющих символов.

    Значение в сообщение об ошибке не попадает.
    """
    if not value.isascii():
        raise SettingsError(f"{name} должен содержать только ASCII-символы")
    if any(ch.isspace() or not ch.isprintable() for ch in value):
        raise SettingsError(f"{name} не должен содержать пробелов и управляющих символов")


def _parse_user_ids(raw: str) -> frozenset[int]:
    """Числовые Telegram user id через запятую; пустые элементы игнорируются."""
    ids: set[int] = set()
    for item in raw.split(","):
        stripped = item.strip()
        if not stripped:
            continue
        if not (stripped.isascii() and stripped.isdigit()):
            raise SettingsError(
                "TELEGRAM_ALLOWED_USER_IDS должен быть списком положительных целых чисел "
                "через запятую"
            )
        value = int(stripped)
        if value <= 0:
            raise SettingsError("TELEGRAM_ALLOWED_USER_IDS: id должен быть положительным")
        ids.add(value)
    return frozenset(ids)


def _parse_float(raw: str, default: float, name: str) -> float:
    stripped = raw.strip()
    if not stripped:
        return default
    try:
        value = float(stripped)
    except ValueError as exc:
        raise SettingsError(f"{name} должен быть числом") from exc
    if value <= 0:
        raise SettingsError(f"{name} должен быть положительным")
    return value


def _parse_float_positive(raw: str, default: float, name: str) -> float:
    """Конечное число > 0 (без верхней границы); пусто — дефолт."""
    stripped = raw.strip()
    if not stripped:
        return default
    try:
        value = float(stripped)
    except ValueError as exc:
        raise SettingsError(f"{name} должен быть числом") from exc
    if not math.isfinite(value) or value <= 0:
        raise SettingsError(f"{name} должен быть положительным числом")
    return value


def _parse_float_nonnegative(raw: str, default: float, name: str) -> float:
    """Конечное число >= 0 (без верхней границы); пусто — дефолт."""
    stripped = raw.strip()
    if not stripped:
        return default
    try:
        value = float(stripped)
    except ValueError as exc:
        raise SettingsError(f"{name} должен быть числом") from exc
    if not math.isfinite(value) or value < 0:
        raise SettingsError(f"{name} должен быть неотрицательным числом")
    return value


def _parse_float_range(
    raw: str, default: float, name: str, minimum: float, maximum: float
) -> float:
    """Число с проверкой диапазона (в отличие от _parse_float допускает 0 и NaN отсекается)."""
    stripped = raw.strip()
    if not stripped:
        return default
    try:
        value = float(stripped)
    except ValueError as exc:
        raise SettingsError(f"{name} должен быть числом") from exc
    if not minimum <= value <= maximum:
        raise SettingsError(f"{name} должен быть в диапазоне от {minimum} до {maximum}")
    return value
