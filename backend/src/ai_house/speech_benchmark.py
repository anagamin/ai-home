"""CLI синтетического теста голосового ввода.

Примеры:
  python -m ai_house.speech_benchmark run --wav phrase.wav --runs 3
  python -m ai_house.speech_benchmark run --wav phrase.wav --runs 1 \\
      --brain-mode deterministic --negative silence=silence.wav \\
      --negative no_wake=no_wake.wav --negative wake_only=wake_only.wav
  python -m ai_house.speech_benchmark synth --text "Нафаня, проверь слежение за домом" \\
      --out phrase.wav

Отчёт — JSON в stdout (без секретов и аудиоданных): latency по этапам,
user/system CPU, ru_maxrss (на Linux, KiB), статусы и краткий транскрипт.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import statistics
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from ai_house.audio_io import (
    DecodedAudio,
    decode_wav,
    silence_pcm,
    write_wav,
)
from ai_house.brain import answer_with_ai
from ai_house.config import Settings, SettingsError
from ai_house.conversation_service import ConversationResult, handle_text_message
from ai_house.conversations import InMemoryConversationStore
from ai_house.db import Database, DatabaseError
from ai_house.frigate import FrigateClient
from ai_house.llm import DeepSeekProvider
from ai_house.notification_events import (
    InMemoryNotificationEventStore,
)
from ai_house.speech_pipeline import SpeechPipeline, create_speech_pipeline
from ai_house.states import InMemoryStateStore, PostgresStateStore
from ai_house.stt import STTError
from ai_house.vad import VadError
from ai_house.voice_command_runs import (
    PostgresVoiceCommandRunStore,
    VoiceCommandRun,
    VoiceCommandRunStore,
)
from ai_house.voice_messages import InMemoryVoiceMessageStore, PostgresVoiceMessageStore
from ai_house.voice_tts import SileroSynthesizer, TTSError
from ai_house.wake_word import WakeWordError

logger = logging.getLogger("ai_house.speech_benchmark")

BrainMode = Literal["deterministic", "normal"]
_MAX_REPORT_TEXT = 20000
_NEGATIVE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_NEGATIVE_EXPECTED: dict[str, str] = {
    "silence": "no_wake",
    "no_wake": "no_wake",
    "wake_only": "no_speech",
}
_NEGATIVE_ALLOWED = frozenset({"no_wake", "no_speech", "empty_transcript"})
BENCHMARK_CONVERSATION_KEY = "speech-benchmark"  # никогда не общая история main


def _round(value: float, digits: int = 2) -> float:
    return round(float(value), digits)


def _usage_snapshot() -> dict[str, float | int | None]:
    """user/system CPU и ru_maxrss (Linux KiB; на Windows resource недоступен)."""
    try:
        import resource
    except ImportError:
        return {"user_seconds": None, "system_seconds": None, "ru_maxrss_kib": None}
    usage = resource.getrusage(resource.RUSAGE_SELF)
    user_seconds = float(usage.ru_utime)
    system_seconds = float(usage.ru_stime)
    ru_maxrss = int(usage.ru_maxrss)
    return {
        "user_seconds": user_seconds,
        "system_seconds": system_seconds,
        "ru_maxrss_kib": ru_maxrss,
    }


def _delta_since(
    before: Mapping[str, float | int | None], after: Mapping[str, float | int | None]
) -> tuple[float | None, float | None]:
    user = (
        float(after["user_seconds"]) - float(before["user_seconds"])
        if before["user_seconds"] is not None and after["user_seconds"] is not None
        else None
    )
    system = (
        float(after["system_seconds"]) - float(before["system_seconds"])
        if before["system_seconds"] is not None and after["system_seconds"] is not None
        else None
    )
    return (None if user is None else round(user, 6), None if system is None else round(system, 6))


def _stt_model_label(settings: Settings) -> str:
    label = f"{settings.speech_stt_model_name}:{settings.speech_stt_quantization}"
    if settings.speech_stt_model_revision:
        label = f"{label}@{settings.speech_stt_model_revision}"
    return label[:128]


def summarize_latency(runs: Sequence[Mapping[str, object]]) -> dict[str, dict[str, float]]:
    """min/median/max по каждому этапу latency среди запусков, где он есть."""
    values: dict[str, list[float]] = {}
    for run in runs:
        latency = run.get("latency_ms")
        if not isinstance(latency, dict):
            continue
        for key, value in latency.items():
            if isinstance(value, int | float) and not isinstance(value, bool):
                values.setdefault(str(key), []).append(float(value))
    summary: dict[str, dict[str, float]] = {}
    for key in sorted(values):
        items = values[key]
        summary[key] = {
            "min": _round(min(items)),
            "median": _round(statistics.median(items)),
            "max": _round(max(items)),
        }
    return summary


def summarize_runs(runs: Sequence[Mapping[str, object]]) -> dict[str, object]:
    statuses: dict[str, int] = {}
    for run in runs:
        status = str(run.get("status", "error"))
        statuses[status] = statuses.get(status, 0) + 1
    return {
        "runs": len(runs),
        "ok_runs": statuses.get("ok", 0),
        "statuses": statuses,
        "latency_ms": summarize_latency(runs),
    }


async def run_benchmark_runs(
    *,
    audio: DecodedAudio,
    runs: int,
    pipeline: SpeechPipeline,
    handle_text: Callable[[str], Awaitable[ConversationResult]],
    settings: Settings,
    source: Literal["synthetic", "file"] = "synthetic",
    run_store: VoiceCommandRunStore | None = None,
    wake_model: str | None = None,
    stt_model: str | None = None,
    clock: Callable[[], float] | None = None,
) -> list[dict[str, object]]:
    """Выполнить N прогонов одного WAV и вернуть отчёты без аудио/секретов."""
    if runs < 1:
        raise ValueError("runs должен быть положительным")
    now_fn = clock or time.time
    wake_label = wake_model or settings.speech_wake_model_name
    stt_label = stt_model or _stt_model_label(settings)
    reports: list[dict[str, object]] = []
    for index in range(1, runs + 1):
        before = _usage_snapshot()
        started = time.perf_counter()
        transcript: str | None = None
        answer_status: str | None = None
        reply_text: str | None = None
        reply_len = 0
        voice_status: str | None = None
        voice_message_id: uuid.UUID | None = None
        status = "error"
        error_code: str | None = None
        wake_score: float | None = None
        latency: dict[str, float] = {}
        try:
            result = pipeline.process(audio.pcm)
            status = result.status
            wake_score = result.wake_score
            latency = dict(result.latency_ms)
            if result.status == "ok" and result.transcript:
                transcript = result.transcript
                brain_started = time.perf_counter()
                conversation = await handle_text(transcript)
                brain_ms = _round((time.perf_counter() - brain_started) * 1000.0)
                latency["brain_ms"] = brain_ms
                latency["total_ms"] = _round((time.perf_counter() - started) * 1000.0)
                answer_status = conversation.answer.status
                reply_len = len(conversation.answer.reply)
                reply_text = conversation.answer.reply[:_MAX_REPORT_TEXT]
                if conversation.voice is not None:
                    voice_status = conversation.voice.status
                    voice_message_id = conversation.voice.message_id
            if run_store is not None:
                run = VoiceCommandRun(
                    id=uuid.uuid4(),
                    source=source,
                    status=status,  # type: ignore[arg-type]
                    wake_model=wake_label,
                    stt_model=stt_label,
                    transcript=transcript[:_MAX_REPORT_TEXT] if transcript else None,
                    reply=reply_text,
                    answer_status=answer_status,  # type: ignore[arg-type]
                    voice_message_id=voice_message_id,
                    wake_score=wake_score,
                    audio_duration_seconds=audio.duration_seconds,
                    command_duration_seconds=(
                        result.command_duration_seconds if result.status == "ok" else None
                    ),
                    latency_ms=latency,
                    created_at=datetime.fromtimestamp(now_fn(), tz=UTC),
                )
                try:
                    await run_store.add(run)
                except DatabaseError as exc:
                    logger.warning("Не удалось записать запуск в БД (%s)", type(exc).__name__)
        except Exception as exc:  # noqa: BLE001 - отчёт должен остаться JSON
            status = "error"
            error_code = type(exc).__name__
            latency["total_ms"] = _round((time.perf_counter() - started) * 1000.0)
        after = _usage_snapshot()
        user_seconds, system_seconds = _delta_since(before, after)
        report: dict[str, object] = {
            "run": index,
            "status": status,
            "transcript": transcript,
            "wake_score": wake_score,
            "answer_status": answer_status,
            "reply_len": reply_len,
            "voice_status": voice_status,
            "voice_message_id": str(voice_message_id) if voice_message_id else None,
            "latency_ms": latency,
            "cpu_user_seconds": user_seconds,
            "cpu_system_seconds": system_seconds,
        }
        if error_code is not None:
            report["error"] = error_code
        reports.append(report)
    return reports


def run_negative_cases(
    negatives: Mapping[str, DecodedAudio], pipeline: SpeechPipeline
) -> list[dict[str, object]]:
    """Негативные клипы: ожидается конкретный не-ok статус, error — провал.

    Для известных имён (`silence`, `no_wake`, `wake_only`) проверяется точный
    статус; для произвольного имени допустимы `no_wake`/`no_speech`/
    `empty_transcript`. Исключение/`error` всегда считается провалом.
    """
    reports: list[dict[str, object]] = []
    for name, audio in negatives.items():
        started = time.perf_counter()
        error_code: str | None = None
        status = "error"
        transcript: str | None = None
        wake_detected = False
        speech_detected = False
        latency: dict[str, float] = {}
        try:
            result = pipeline.process(audio.pcm)
            status = result.status
            transcript = result.transcript
            wake_detected = result.wake_detected
            speech_detected = result.speech_detected
            latency = dict(result.latency_ms)
        except Exception as exc:  # noqa: BLE001 - негатив фиксируется в отчёте
            error_code = type(exc).__name__
            latency["total_ms"] = _round((time.perf_counter() - started) * 1000.0)
        expected = _NEGATIVE_EXPECTED.get(name)
        if expected is not None:
            passed = status == expected
            expected_report: object = expected
        else:
            passed = status in _NEGATIVE_ALLOWED
            expected_report = sorted(_NEGATIVE_ALLOWED)
        item: dict[str, object] = {
            "name": name,
            "status": status,
            "expected_status": expected_report,
            "ok": passed,
            "wake_detected": wake_detected,
            "speech_detected": speech_detected,
            "transcript": transcript,
            "latency_ms": latency,
        }
        if error_code is not None:
            item["error"] = error_code
        reports.append(item)
    return reports


def synthesize_phrase(
    settings: Settings,
    *,
    text: str,
    out_path: str,
    lead_silence_seconds: float = 1.0,
    tail_silence_seconds: float = 1.0,
    synthesizer: object | None = None,
) -> dict[str, object]:
    """Синтез фразы Silero TTS → WAV в родной частоте Silero (48 кГц) с тишиной.

    Ресемплинг в 16 кГц выполняет speech-worker (там есть soxr); voice-образу
    soxr не нужен. В отчёт не пишется путь к сгенерированному файлу.
    """
    if lead_silence_seconds < 0 or tail_silence_seconds < 0:
        raise ValueError("длительности тишины не могут быть отрицательными")
    synth = synthesizer
    if synth is None:
        synth = SileroSynthesizer(
            model_path=settings.voice_tts_model_path,
            model_id=settings.voice_tts_model_id,
            speaker=settings.voice_tts_speaker,
            sample_rate=settings.voice_tts_sample_rate,
            threads=settings.voice_tts_threads,
            max_text_length=max(
                settings.voice_tts_max_text_length, settings.voice_chat_max_text_length
            ),
        )
    wav_bytes = synth.synthesize(text)  # type: ignore[attr-defined]
    if not isinstance(wav_bytes, bytes):
        raise ValueError("синтезатор не вернул WAV")
    decoded = decode_wav(
        wav_bytes,
        max_bytes=64 * 1024 * 1024,
        max_duration_seconds=120.0,
        target_rate=None,
    )
    source_rate = decoded.sample_rate
    pcm = (
        silence_pcm(lead_silence_seconds, source_rate)
        + decoded.pcm
        + silence_pcm(tail_silence_seconds, source_rate)
    )
    total_duration = len(pcm) / 2 / source_rate
    if total_duration > settings.speech_max_audio_seconds:
        raise ValueError(
            f"итоговый WAV длиннее SPEECH_MAX_AUDIO_SECONDS={settings.speech_max_audio_seconds}"
        )
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    write_wav(str(target), pcm, source_rate)
    return {
        "status": "ok",
        "written": True,
        "duration_seconds": _round(total_duration, 3),
        "sample_rate": source_rate,
        "channels": 1,
        "bits_per_sample": 16,
        "note": "решение 48→16 кГц выполняет speech-worker (soxr)",
    }


def _parse_negative(raw: str) -> tuple[str, str]:
    if "=" not in raw:
        raise ValueError("--negative ожидает NAME=PATH")
    name, path = raw.split("=", 1)
    name = name.strip()
    path = path.strip()
    if not name or not path:
        raise ValueError("--negative ожидает NAME=PATH")
    if _NEGATIVE_NAME_RE.fullmatch(name) is None:
        raise ValueError("имя негативного клипа: только [A-Za-z0-9_-]{1,64}, без путей/слешей")
    return name, path


class _BenchmarkDeps:
    """Изолированные зависимости CLI.

    По умолчанию: история диалога — только память (отдельный ключ, не общая
    `main`), `voice_messages` не используется (`speak=False`, озвучки нет),
    состояния читаются из PostgreSQL только на чтение при настроенном пароле.
    Запись запусков — только `--record-db`, постановка в реальную очередь
    `voice_messages` — только `--enqueue-voice`, LLM-путь — только `--llm`/
    `--brain-mode normal`.
    """

    def __init__(
        self,
        settings: Settings,
        mode: BrainMode,
        record_db: bool,
        enqueue_voice: bool = False,
    ) -> None:
        self.settings = settings
        self.mode = mode
        self.database: Database | None = None
        self.frigate = FrigateClient(settings.frigate_url, settings.frigate_timeout_seconds)
        self.ai: DeepSeekProvider | None = None
        self.record_db = record_db
        self.enqueue_voice = enqueue_voice
        if mode == "normal" and settings.llm_api_key:
            self.ai = DeepSeekProvider(
                settings.llm_api_key,
                base_url=settings.llm_base_url,
                model=settings.llm_model,
                timeout_seconds=settings.llm_timeout_seconds,
                max_tokens=settings.llm_max_tokens,
            )
        if record_db and not settings.postgres_password:
            raise SettingsError("--record-db требует настроенный PostgreSQL (POSTGRES_PASSWORD)")
        self.conversations = InMemoryConversationStore()
        self.notifications = InMemoryNotificationEventStore()
        if settings.postgres_password:
            self.database = Database(settings)
            self.states = PostgresStateStore(self.database)
            if enqueue_voice:
                self.voice_messages = PostgresVoiceMessageStore(self.database)
            else:
                self.voice_messages = InMemoryVoiceMessageStore(
                    notification_events=self.notifications
                )
            self.run_store: VoiceCommandRunStore | None = (
                PostgresVoiceCommandRunStore(self.database) if record_db else None
            )
        else:
            self.states = InMemoryStateStore()
            self.voice_messages = InMemoryVoiceMessageStore(notification_events=self.notifications)
            self.run_store = None
        self.stores = {
            "history": "memory-isolated",
            "states": "postgres" if settings.postgres_password else "memory",
            "voice_messages": (
                "postgres"
                if (enqueue_voice and settings.postgres_password)
                else ("memory" if enqueue_voice else "disabled")
            ),
            "runs": "postgres" if self.run_store is not None else "disabled",
        }

    async def handle_text(self, text: str) -> ConversationResult:
        return await handle_text_message(
            text,
            settings=self.settings,
            frigate=self.frigate,
            ai=self.ai if self.mode == "normal" else None,
            conversations=self.conversations,
            states=self.states,
            notifications=self.notifications,
            voice_messages=self.voice_messages,
            speak=self.enqueue_voice,
            source="synthetic",
            conversation_key=BENCHMARK_CONVERSATION_KEY,
            answer_fn=answer_with_ai,
        )

    async def aclose(self) -> None:
        await self.frigate.aclose()
        if self.ai is not None:
            await self.ai.aclose()
        if self.database is not None:
            await self.database.close()


def _load_audio(settings: Settings, path: str) -> DecodedAudio:
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError("WAV-файл не найден")
    data = target.read_bytes()
    return decode_wav(
        data,
        max_bytes=settings.speech_max_audio_bytes,
        max_duration_seconds=settings.speech_max_audio_seconds,
    )


async def _run_command(args: argparse.Namespace) -> tuple[int, dict[str, object]]:
    settings = Settings.from_env()
    if args.runs < 1 or args.runs > 100:
        raise SettingsError("--runs должен быть в диапазоне 1..100")
    if args.llm:
        mode: BrainMode = "normal"
    elif args.brain_mode in ("normal", "llm"):
        mode = "normal"
    else:
        mode = "deterministic"
    audio = _load_audio(settings, args.wav)
    negatives: dict[str, DecodedAudio] = {}
    for raw in args.negative or []:
        name, path = _parse_negative(raw)
        if name in negatives:
            raise SettingsError(f"повторяющееся имя негативного клипа: {name}")
        negatives[name] = _load_audio(settings, path)

    pipeline = create_speech_pipeline(settings)
    load_started = time.perf_counter()
    try:
        pipeline.load()
    except (WakeWordError, VadError, STTError) as exc:
        raise RuntimeError(f"модели недоступны: {exc}") from exc
    model_load_ms = _round((time.perf_counter() - load_started) * 1000.0)

    deps = _BenchmarkDeps(settings, mode, args.record_db, args.enqueue_voice)
    usage_before = _usage_snapshot()
    try:
        runs = await run_benchmark_runs(
            audio=audio,
            runs=args.runs,
            pipeline=pipeline,
            handle_text=deps.handle_text,
            settings=settings,
            source="synthetic",
            run_store=deps.run_store,
        )
        negative_reports = run_negative_cases(negatives, pipeline) if negatives else []
    finally:
        await deps.aclose()
    usage_after = _usage_snapshot()
    user_seconds, system_seconds = _delta_since(usage_before, usage_after)
    summary = summarize_runs(runs)
    negatives_ok = all(bool(item["ok"]) for item in negative_reports)
    report: dict[str, object] = {
        "command": "run",
        "mode": mode,
        "source": "synthetic",
        "enqueue_voice": deps.enqueue_voice,
        "stores": deps.stores,
        "models": {
            "wake_model": settings.speech_wake_model_name,
            "stt_model": _stt_model_label(settings),
            "stt_model_revision": settings.speech_stt_model_revision,
            "stt_quantization": settings.speech_stt_quantization,
        },
        "audio": {
            "duration_seconds": _round(audio.duration_seconds, 3),
            "sample_rate": audio.sample_rate,
            "original_sample_rate": audio.original_sample_rate,
        },
        "model_load_ms": model_load_ms,
        "runs_requested": args.runs,
        "runs": runs,
        "summary": summary,
        "negatives": negative_reports,
        "negatives_ok": negatives_ok,
        "resources": {
            "user_seconds": user_seconds,
            "system_seconds": system_seconds,
            "ru_maxrss_kib": usage_after["ru_maxrss_kib"],
            "ru_maxrss_note": "Linux KiB; null если resource недоступен",
        },
    }
    all_ok = int(summary["ok_runs"]) == args.runs and negatives_ok
    return (0 if all_ok else 1), report


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m ai_house.speech_benchmark",
        description="Синтетический тест голосового ввода (wake word → VAD → STT → мозг).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    run_parser = sub.add_parser("run", help="прогон WAV через пайплайн и мозг")
    run_parser.add_argument("--wav", required=True, help="PCM16 mono WAV (48 кГц ресемплится)")
    run_parser.add_argument("--runs", type=int, default=1, help="число прогонов (1..100)")
    run_parser.add_argument(
        "--brain-mode",
        choices=("deterministic", "normal", "llm"),
        default=None,
        help="deterministic (по умолчанию, без LLM) или normal/llm (DeepSeek при LLM_API_KEY)",
    )
    run_parser.add_argument(
        "--llm",
        action="store_true",
        help="opt-in: LLM-путь (эквивалент --brain-mode normal)",
    )
    run_parser.add_argument(
        "--negative",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="негативный клип (повторяемый): silence/no_wake/wake_only или своё имя [A-Za-z0-9_-]",
    )
    run_parser.add_argument(
        "--record-db",
        action="store_true",
        help="opt-in: записать запуски в voice_command_runs (нужен PostgreSQL)",
    )
    run_parser.add_argument(
        "--enqueue-voice",
        action="store_true",
        help="opt-in: ставить ответ в voice_messages (по умолчанию озвучка не ставится)",
    )
    run_parser.add_argument("--json-out", default=None, help="дописать JSON-отчёт в файл")
    synth_parser = sub.add_parser("synth", help="синтез фразы Silero TTS в WAV 48 кГц")
    synth_parser.add_argument("--text", required=True)
    synth_parser.add_argument("--out", required=True)
    synth_parser.add_argument("--lead-silence-seconds", type=float, default=1.0)
    synth_parser.add_argument("--tail-silence-seconds", type=float, default=1.0)
    return parser.parse_args(argv)


def _write_report(report: dict[str, object], json_out: str | None) -> None:
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if json_out:
        target = Path(json_out)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        args = _parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    if args.command == "synth":
        try:
            settings = Settings.from_env()
            report = synthesize_phrase(
                settings,
                text=args.text,
                out_path=args.out,
                lead_silence_seconds=args.lead_silence_seconds,
                tail_silence_seconds=args.tail_silence_seconds,
            )
            _write_report(report, None)
            return 0
        except (SettingsError, TTSError, ValueError, OSError) as exc:
            print(f"Синтез не выполнен: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
    try:
        code, report = asyncio.run(_run_command(args))
        _write_report(report, args.json_out)
        return code
    except (SettingsError, TTSError, ValueError, OSError, RuntimeError, DatabaseError) as exc:
        print(f"Бенчмарк не выполнен: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - короткий код ошибки без traceback/секретов
        print(f"Бенчмарк не выполнен: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
