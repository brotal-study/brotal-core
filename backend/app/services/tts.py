"""Sintesis de voz neural con edge-tts, marcas de tiempo por oracion y cache en disco (v1.0.2).

Contrato:
- Cache en ~/.brotal/tts_cache/{course_id}/{hash}.mp3 y {hash}.timings.json (respeta BROTAL_HOME).
- Voces neurales en espanol con fallback automatico:
  es-CL-LorenzoNeural -> es-MX-JorgeNeural -> es-ES-AlvaroNeural.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from app.cloud.storage import MediaCache, compute_cloud_tts_hash, get_media_cache
from app.config import tts_cache_dir
from app.services.math_verifier import (
    normalize_latex_delimiters,
    preprocess_math_markdown,
)

DEFAULT_VOICES = (
    "es-CL-LorenzoNeural",
    "es-MX-JorgeNeural",
    "es-ES-AlvaroNeural",
)

ENGLISH_VOICES = (
    "en-US-AriaNeural",
    "en-GB-SoniaNeural",
    "en-US-GuyNeural",
)

ENGLISH_ACCENT_VOICES: dict[str, tuple[str, ...]] = {
    "us": ("en-US-AriaNeural", "en-US-GuyNeural", "en-GB-SoniaNeural"),
    "gb": ("en-GB-SoniaNeural", "en-US-AriaNeural", "en-US-GuyNeural"),
    "au": ("en-AU-NatashaNeural", "en-GB-SoniaNeural", "en-US-AriaNeural"),
}

ENGLISH_ROLE_VOICES: dict[str, tuple[str, ...]] = {
    "teacher": ("en-US-JennyNeural", "en-US-AriaNeural"),
    "partner": ("en-US-AndrewNeural", "en-US-GuyNeural"),
}

MAX_PHRASE_TTS_CHARS = 1200


class TtsSynthesisError(RuntimeError):
    """Error al sintetizar audio con edge-tts."""


@dataclass(frozen=True)
class TtsAudioResult:
    """Resultado de sintesis/cache de audio TTS independiente del backend (disco local o R2)."""

    audio_bytes: bytes
    storage_key: str
    cache_hit: bool
    backend: str
    local_path: Path | None = None


def _safe_course_segment(course_id: str) -> str:
    return "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in course_id) or "default"


def _node_tts_keys(
    course_id: str,
    cleaned_text: str,
    voice: str,
    *,
    shared_cloud: bool,
) -> tuple[str, str]:
    if shared_cloud:
        digest = compute_cloud_tts_hash(voice, cleaned_text)
        return f"tts/{digest}.mp3", f"tts/{digest}.timings.json"
    safe_course = _safe_course_segment(course_id)
    h = compute_tts_hash(cleaned_text, voice)
    return f"{safe_course}/{h}.mp3", f"{safe_course}/{h}.timings.json"


def _phrase_tts_key(
    course_id: str,
    spoken_text: str,
    *,
    lang: str,
    accent: str,
    norm_role: str,
    primary_voice: str,
    shared_cloud: bool,
) -> str:
    if shared_cloud:
        digest = compute_cloud_tts_hash(primary_voice, spoken_text)
        return f"tts/phrase_{digest}.mp3"
    safe_course = _safe_course_segment(course_id)
    digest = hashlib.sha256(
        f"phrase::{lang}::{accent}::{norm_role}::{primary_voice}::{spoken_text}".encode()
    ).hexdigest()[:32]
    return f"{safe_course}/{digest}.mp3"


def _cinema_act_key(
    course_id: str,
    cleaned_text: str,
    primary_voice: str,
    *,
    shared_cloud: bool,
) -> str:
    if shared_cloud:
        digest = compute_cloud_tts_hash(primary_voice, cleaned_text)
        return f"tts/cinema_{digest}.mp3"
    safe_course = _safe_course_segment(course_id)
    digest = hashlib.sha256(f"cinema::{primary_voice}::{cleaned_text}".encode()).hexdigest()[:24]
    return f"{safe_course}/cinema_{digest}.mp3"


def _temp_synth_path(prefix: str = "brotal_tts") -> Path:
    return Path(tempfile.gettempdir()) / f"{prefix}_{uuid.uuid4().hex}.tmp.mp3"


def _strip_markdown_tables(text: str) -> str:
    """Elimina bloques de tablas Markdown (con o sin pipes exteriores) para que el TTS no lea sintaxis."""
    lines = text.splitlines()
    out: list[str] = []
    sep_re = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")
    i = 0
    while i < len(lines):
        # Detecta cabecera seguida de separador |---|---|
        if (
            i + 1 < len(lines)
            and "|" in lines[i]
            and sep_re.match(lines[i + 1])
        ):
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                i += 1
            out.append("")
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def strip_code_blocks_and_markdown_for_tts(text: str) -> str:
    """Elimina bloques ```...```, bloques $$...$$ / \\[...\\], formulas inline $...$ / \\(...\\), tablas y marcadores ** / ` para TTS."""
    if not text:
        return ""
    normalized = normalize_latex_delimiters(text)
    without_fences = re.sub(r"```[\s\S]*?```", "\n\n", normalized)
    without_fences = re.sub(r"```[\s\S]*$", "", without_fences)
    without_display_math = re.sub(r"\$\$[\s\S]*?\$\$", "\n\n", without_fences)
    without_display_math = re.sub(r"\$\$[\s\S]*$", "", without_display_math)
    without_tables = _strip_markdown_tables(without_display_math)
    # Proteger montos monetarios ($100.000) antes de limpiar formulas inline $...$
    currency_safe = preprocess_math_markdown(without_tables)
    without_inline_math = re.sub(r"(?<!\\)\$(?:\\.|[^$\\\n])+?(?<!\\)\$", " ", currency_safe)
    without_inline_math = without_inline_math.replace(r"\$", "$")
    without_md = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", without_inline_math)
    without_md = without_md.replace("**", "")
    without_md = re.sub(r"`([^`\n]+)`", r"\1", without_md)
    without_md = without_md.replace("`", "")

    paragraphs: list[str] = []
    for raw_p in re.split(r"\n{2,}", without_md):
        clean_p = re.sub(r"[ \t]+", " ", raw_p).strip()
        clean_p = re.sub(r"\s+([,.;:!?])", r"\1", clean_p)
        if clean_p:
            paragraphs.append(clean_p)
    return "\n\n".join(paragraphs)


def compute_tts_hash(text: str, voice: str) -> str:
    narrated = strip_code_blocks_and_markdown_for_tts(text) or text.strip()
    payload = f"{voice}::{narrated}".encode()
    return hashlib.sha256(payload).hexdigest()[:24]


def cached_tts_path(course_id: str, text: str, voice: str = DEFAULT_VOICES[0]) -> Path:
    safe_course = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in course_id) or "default"
    course_dir = tts_cache_dir() / safe_course
    course_dir.mkdir(parents=True, exist_ok=True)
    h = compute_tts_hash(text, voice)
    return course_dir / f"{h}.mp3"


def cached_tts_timings_path(course_id: str, text: str, voice: str = DEFAULT_VOICES[0]) -> Path:
    return cached_tts_path(course_id, text, voice).with_suffix(".timings.json")


def split_story_sentences(text: str) -> list[str]:
    """Divide story_script en oraciones (solo prosa sin bloques de codigo) preservando el orden de los parrafos."""
    prose = strip_code_blocks_and_markdown_for_tts(text)
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", prose) if p.strip()]
    sentences: list[str] = []
    for p in paragraphs:
        parts = [s.strip() for s in re.split(r"(?<=[.!?])\s+", p) if s.strip()]
        sentences.extend(parts if parts else [p])
    return sentences


def _ticks_to_seconds(val: float) -> float:
    fval = float(val)
    if fval >= 10_000:
        return round(fval / 10_000_000.0, 3)
    return round(fval, 3)


def _group_word_boundaries_into_sentences(
    text: str,
    word_events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not word_events:
        return []
    target_sentences = split_story_sentences(text)
    if not target_sentences:
        return []

    total_chars = max(1, sum(len(s) for s in target_sentences))
    total_words = len(word_events)
    grouped: list[dict[str, Any]] = []
    word_cursor = 0

    for idx, sent in enumerate(target_sentences):
        if word_cursor >= total_words:
            break
        if idx == len(target_sentences) - 1:
            slice_words = word_events[word_cursor:]
        else:
            approx_count = max(1, round((len(sent) / total_chars) * total_words))
            end_cursor = min(total_words, word_cursor + approx_count)
            # Intentar cortar en palabra cercana si coincide con el final de la oracion
            slice_words = word_events[word_cursor:end_cursor]
            word_cursor = end_cursor

        if slice_words:
            start_sec = float(slice_words[0]["start"])
            end_sec = float(slice_words[-1]["end"])
            if end_sec <= start_sec:
                end_sec = round(start_sec + 0.25, 3)
            grouped.append(
                {
                    "text": sent,
                    "start": round(start_sec, 3),
                    "end": round(end_sec, 3),
                }
            )

    return grouped


def _derive_words_from_sentences(
    text: str,
    sentence_events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Deriva tiempos proporcionales por palabra dentro de cada oracion cuando edge-tts no emite WordBoundary."""
    target_sentences = split_story_sentences(text)
    if not target_sentences:
        return []

    if len(sentence_events) == len(target_sentences):
        source_sentences = [
            {
                "text": target_sentences[i],
                "start": float(sentence_events[i].get("start", 0.0)),
                "end": float(sentence_events[i].get("end", 0.0)),
            }
            for i in range(len(target_sentences))
        ]
    elif sentence_events:
        total_end = max(float(sentence_events[-1].get("end", 0.0)), len(target_sentences) * 2.5)
        total_chars = max(1, sum(len(s) for s in target_sentences))
        cursor = 0.0
        source_sentences = []
        for idx, s in enumerate(target_sentences):
            dur = (len(s) / total_chars) * total_end
            end_t = total_end if idx == len(target_sentences) - 1 else round(cursor + dur, 3)
            source_sentences.append({"text": s, "start": round(cursor, 3), "end": max(round(cursor + 0.1, 3), end_t)})
            cursor = end_t
    else:
        cursor = 0.0
        source_sentences = []
        for s in target_sentences:
            tokens = [w for w in s.split() if w]
            dur = max(0.8, len(tokens) * 0.34)
            end_t = round(cursor + dur, 3)
            source_sentences.append({"text": s, "start": round(cursor, 3), "end": end_t})
            cursor = end_t

    words_out: list[dict[str, Any]] = []
    for sent in source_sentences:
        s_text = str(sent["text"]).strip()
        tokens = [w for w in re.split(r"\s+", s_text) if w]
        if not tokens:
            continue
        s_start = float(sent["start"])
        s_end = max(s_start + 0.1, float(sent["end"]))
        s_dur = s_end - s_start
        weights = [max(1, len(t)) for t in tokens]
        total_w = sum(weights)
        acc = 0
        for idx, (tok, w) in enumerate(zip(tokens, weights, strict=True)):
            w_start = s_start + (acc / total_w) * s_dur
            acc += w
            w_end = s_end if idx == len(tokens) - 1 else s_start + (acc / total_w) * s_dur
            words_out.append(
                {
                    "text": tok,
                    "start": round(w_start, 3),
                    "end": round(max(w_start + 0.04, w_end), 3),
                }
            )
    return words_out


async def _run_edge_tts(text: str, voice: str, out_path: Path) -> dict[str, list[dict[str, Any]]]:
    import edge_tts  # type: ignore[import-untyped]

    communicate = edge_tts.Communicate(text=text, voice=voice)
    audio_chunks: list[bytes] = []
    sentence_events: list[dict[str, Any]] = []
    word_events: list[dict[str, Any]] = []

    async for chunk in communicate.stream():
        ctype = chunk.get("type")
        if ctype == "audio":
            data = chunk.get("data")
            if isinstance(data, (bytes, bytearray)):
                audio_chunks.append(bytes(data))
        elif ctype in ("SentenceBoundary", "WordBoundary"):
            offset = _ticks_to_seconds(chunk.get("offset", 0))
            duration = _ticks_to_seconds(chunk.get("duration", 0))
            end_sec = round(offset + max(0.05, duration), 3)
            ev = {
                "text": str(chunk.get("text") or "").strip(),
                "start": offset,
                "end": end_sec,
            }
            if ctype == "SentenceBoundary" and ev["text"]:
                sentence_events.append(ev)
            elif ctype == "WordBoundary" and ev["text"]:
                word_events.append(ev)

    if audio_chunks:
        out_path.write_bytes(b"".join(audio_chunks))

    sentences = (
        sentence_events
        if sentence_events
        else _group_word_boundaries_into_sentences(text, word_events)
    )
    words = word_events if word_events else _derive_words_from_sentences(text, sentences)
    return {"sentences": sentences, "words": words}


def _normalize_timings_payload(text: str, raw: Any) -> dict[str, list[dict[str, Any]]]:
    """Normaliza tanto caches antiguos (lista de sentences) como nuevos ({sentences, words})."""
    sentences: list[dict[str, Any]] = []
    words: list[dict[str, Any]] = []

    if isinstance(raw, list):
        sentences = [x for x in raw if isinstance(x, dict)]
    elif isinstance(raw, dict):
        raw_s = raw.get("sentences")
        raw_w = raw.get("words")
        if isinstance(raw_s, list):
            sentences = [x for x in raw_s if isinstance(x, dict)]
        if isinstance(raw_w, list):
            words = [x for x in raw_w if isinstance(x, dict)]

    if not sentences and words:
        sentences = _group_word_boundaries_into_sentences(text, words)
    if not words:
        words = _derive_words_from_sentences(text, sentences)

    return {"sentences": sentences, "words": words}


async def synthesize_node_tts_media(
    *,
    course_id: str,
    text: str,
    voice: str | None = None,
    media_cache: MediaCache | None = None,
) -> TtsAudioResult:
    """Sintetiza o lee desde MediaCache (disco local en local, R2/temp en cloud) el MP3 y sus timings."""
    cleaned = strip_code_blocks_and_markdown_for_tts(text)
    if not cleaned:
        raise TtsSynthesisError("El nodo no tiene story_script para sintetizar.")

    cache = media_cache if media_cache is not None else get_media_cache()
    voices_to_try = [voice] if voice else list(DEFAULT_VOICES)
    primary_voice = voices_to_try[0]
    mp3_key, timings_key = _node_tts_keys(
        course_id,
        cleaned,
        primary_voice,
        shared_cloud=cache.is_shared_cloud,
    )

    cached_bytes = cache.get_bytes(mp3_key)
    if cached_bytes:
        if not cache.exists(timings_key):
            fallback_payload = _normalize_timings_payload(cleaned, {})
            cache.put_bytes(
                timings_key,
                json.dumps(fallback_payload, ensure_ascii=False).encode("utf-8"),
                content_type="application/json",
            )
        local_path = None if cache.is_shared_cloud else cache.materialize_path(mp3_key)
        return TtsAudioResult(
            audio_bytes=cached_bytes,
            storage_key=mp3_key,
            cache_hit=True,
            backend=cache.backend_name,
            local_path=local_path,
        )

    last_err: Exception | None = None
    tmp_path = _temp_synth_path("brotal_node_tts")
    for candidate_voice in voices_to_try:
        try:
            timings_result = await _run_edge_tts(cleaned, candidate_voice, tmp_path)
            if tmp_path.is_file() and tmp_path.stat().st_size > 0:
                audio_bytes = tmp_path.read_bytes()
                tmp_path.unlink(missing_ok=True)
                normalized = _normalize_timings_payload(cleaned, timings_result)
                cache.put_bytes(mp3_key, audio_bytes, content_type="audio/mpeg")
                cache.put_bytes(
                    timings_key,
                    json.dumps(normalized, ensure_ascii=False).encode("utf-8"),
                    content_type="application/json",
                )
                local_path = None if cache.is_shared_cloud else cache.materialize_path(mp3_key)
                return TtsAudioResult(
                    audio_bytes=audio_bytes,
                    storage_key=mp3_key,
                    cache_hit=False,
                    backend=cache.backend_name,
                    local_path=local_path,
                )
            raise TtsSynthesisError("edge-tts genero un archivo vacio")
        except (OSError, RuntimeError, ValueError, TtsSynthesisError) as exc:
            last_err = exc
            tmp_path.unlink(missing_ok=True)
            continue

    raise TtsSynthesisError(f"No se pudo sintetizar audio edge-tts: {last_err}") from last_err


async def synthesize_node_tts(
    *,
    course_id: str,
    text: str,
    voice: str | None = None,
    media_cache: MediaCache | None = None,
) -> Path:
    """Devuelve la ruta al MP3 en cache (y guarda .timings.json con sentences y words), o lo sintetiza con edge-tts."""
    cache = media_cache if media_cache is not None else get_media_cache()
    res = await synthesize_node_tts_media(
        course_id=course_id,
        text=text,
        voice=voice,
        media_cache=cache,
    )
    if res.local_path is not None and res.local_path.is_file():
        return res.local_path
    materialized = cache.materialize_path(res.storage_key, data=res.audio_bytes)
    if materialized is None:
        raise TtsSynthesisError("No se pudo materializar el audio TTS.")
    return materialized


def get_node_tts_timings_data(
    *,
    course_id: str,
    text: str,
    voice: str | None = None,
    media_cache: MediaCache | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Devuelve {'sentences': [...], 'words': [...]} asegurando que words nunca quede vacio."""
    cleaned = strip_code_blocks_and_markdown_for_tts(text)
    if not cleaned:
        return {"sentences": [], "words": []}
    cache = media_cache if media_cache is not None else get_media_cache()
    voices_to_try = [voice] if voice else list(DEFAULT_VOICES)
    for candidate_voice in voices_to_try:
        _, timings_key = _node_tts_keys(
            course_id,
            cleaned,
            candidate_voice,
            shared_cloud=cache.is_shared_cloud,
        )
        raw_bytes = cache.get_bytes(timings_key)
        if raw_bytes:
            try:
                loaded = json.loads(raw_bytes.decode("utf-8"))
                return _normalize_timings_payload(cleaned, loaded)
            except (UnicodeDecodeError, json.JSONDecodeError):
                break
    return _normalize_timings_payload(cleaned, {})


def clear_node_tts_cache(
    course_id: str,
    text: str | None = None,
    *,
    media_cache: MediaCache | None = None,
) -> None:
    """Elimina archivos .mp3 y .timings.json en cache local al regenerar una historia (no borra cache compartida Cloud)."""
    if not text or not text.strip():
        return
    cache = media_cache if media_cache is not None else get_media_cache()
    if cache.is_shared_cloud:
        return
    cleaned = strip_code_blocks_and_markdown_for_tts(text) or text.strip()
    for candidate_voice in DEFAULT_VOICES:
        mp3_key, timings_key = _node_tts_keys(
            course_id,
            cleaned,
            candidate_voice,
            shared_cloud=False,
        )
        cache.delete(mp3_key)
        cache.delete(timings_key)


def _prepare_phrase_for_tts(text: str, lang: str) -> str:
    base = strip_code_blocks_and_markdown_for_tts(text).strip() or text.strip()
    blank_word = " blank " if lang == "en" else " espacio "
    normalized = re.sub(r"_{2,}", blank_word, base)
    return re.sub(r"\s+", " ", normalized).strip()


async def synthesize_phrase_tts_media(
    *,
    course_id: str,
    text: str,
    lang: Literal["en", "es"] = "en",
    accent: Literal["us", "gb", "au"] = "us",
    voice_role: str = "default",
    media_cache: MediaCache | None = None,
) -> TtsAudioResult:
    """Sintetiza y cachea por SHA-256 una frase corta usando MediaCache (disco local o R2/temp en Cloud)."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("El texto para TTS no puede estar vacio.")
    if len(text) > MAX_PHRASE_TTS_CHARS:
        raise ValueError(f"El texto excede el limite de {MAX_PHRASE_TTS_CHARS} caracteres.")

    spoken = _prepare_phrase_for_tts(raw, lang)
    if not spoken:
        raise ValueError("El texto no contiene contenido sintetizable.")

    norm_role = voice_role if voice_role in ("default", "teacher", "partner") else "default"

    if lang == "es":
        voices_to_try = list(DEFAULT_VOICES)
    else:
        accent_voices = list(ENGLISH_ACCENT_VOICES.get(accent, ENGLISH_VOICES))
        if norm_role in ENGLISH_ROLE_VOICES:
            voices_to_try = list(dict.fromkeys([*ENGLISH_ROLE_VOICES[norm_role], *accent_voices]))
        else:
            voices_to_try = accent_voices

    primary_voice = voices_to_try[0]
    cache = media_cache if media_cache is not None else get_media_cache()
    key = _phrase_tts_key(
        course_id,
        spoken,
        lang=lang,
        accent=accent,
        norm_role=norm_role,
        primary_voice=primary_voice,
        shared_cloud=cache.is_shared_cloud,
    )

    cached_bytes = cache.get_bytes(key)
    if cached_bytes:
        local_path = None if cache.is_shared_cloud else cache.materialize_path(key)
        return TtsAudioResult(
            audio_bytes=cached_bytes,
            storage_key=key,
            cache_hit=True,
            backend=cache.backend_name,
            local_path=local_path,
        )

    last_err: Exception | None = None
    tmp_path = _temp_synth_path("brotal_phrase_tts")
    for candidate_voice in voices_to_try:
        try:
            await _run_edge_tts(spoken, candidate_voice, tmp_path)
            if tmp_path.is_file() and tmp_path.stat().st_size > 0:
                audio_bytes = tmp_path.read_bytes()
                tmp_path.unlink(missing_ok=True)
                cache.put_bytes(key, audio_bytes, content_type="audio/mpeg")
                local_path = None if cache.is_shared_cloud else cache.materialize_path(key)
                return TtsAudioResult(
                    audio_bytes=audio_bytes,
                    storage_key=key,
                    cache_hit=False,
                    backend=cache.backend_name,
                    local_path=local_path,
                )
            raise TtsSynthesisError("edge-tts genero un archivo vacio")
        except (OSError, RuntimeError, ValueError, TtsSynthesisError) as exc:
            last_err = exc
            tmp_path.unlink(missing_ok=True)
            continue

    raise TtsSynthesisError(f"No se pudo sintetizar frase edge-tts: {last_err}") from last_err


async def synthesize_phrase_tts(
    *,
    course_id: str,
    text: str,
    lang: Literal["en", "es"] = "en",
    accent: Literal["us", "gb", "au"] = "us",
    voice_role: str = "default",
    media_cache: MediaCache | None = None,
) -> Path:
    """Sintetiza y cachea por SHA-256 una frase corta en ingles o espanol."""
    cache = media_cache if media_cache is not None else get_media_cache()
    res = await synthesize_phrase_tts_media(
        course_id=course_id,
        text=text,
        lang=lang,
        accent=accent,
        voice_role=voice_role,
        media_cache=cache,
    )
    if res.local_path is not None and res.local_path.is_file():
        return res.local_path
    materialized = cache.materialize_path(res.storage_key, data=res.audio_bytes)
    if materialized is None:
        raise TtsSynthesisError("No se pudo materializar el audio de la frase TTS.")
    return materialized


def cinema_act_audio_path(course_id: str, text: str, voice: str | None = None) -> Path:
    """Ruta determinista en cache (~/.brotal/tts_cache/{course_id}/cinema_{hash}.mp3) para un acto de Modo Cine."""
    primary_voice = voice or DEFAULT_VOICES[0]
    cleaned = strip_code_blocks_and_markdown_for_tts(text).strip() or (text or "").strip()
    safe_course = _safe_course_segment(course_id)
    course_dir = tts_cache_dir() / safe_course
    course_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(f"cinema::{primary_voice}::{cleaned}".encode()).hexdigest()[:24]
    return course_dir / f"cinema_{digest}.mp3"


def has_cinema_act_audio(
    course_id: str,
    text: str,
    voice: str | None = None,
    *,
    media_cache: MediaCache | None = None,
) -> bool:
    """Verifica si el audio del acto de Modo Cine existe en el MediaCache activo (disco local o R2)."""
    cleaned = strip_code_blocks_and_markdown_for_tts(text).strip() or (text or "").strip()
    if not cleaned:
        return False
    primary_voice = voice or DEFAULT_VOICES[0]
    cache = media_cache if media_cache is not None else get_media_cache()
    key = _cinema_act_key(course_id, cleaned, primary_voice, shared_cloud=cache.is_shared_cloud)
    return cache.exists(key)


def get_cinema_act_audio_bytes(
    course_id: str,
    text: str,
    voice: str | None = None,
    *,
    media_cache: MediaCache | None = None,
) -> bytes | None:
    """Lee los bytes MP3 de un acto de Modo Cine desde el MediaCache activo (disco local o R2)."""
    cleaned = strip_code_blocks_and_markdown_for_tts(text).strip() or (text or "").strip()
    if not cleaned:
        return None
    primary_voice = voice or DEFAULT_VOICES[0]
    cache = media_cache if media_cache is not None else get_media_cache()
    key = _cinema_act_key(course_id, cleaned, primary_voice, shared_cloud=cache.is_shared_cloud)
    return cache.get_bytes(key)


async def _synthesize_single_cinema_act(
    course_id: str,
    text: str,
    voice: str | None = None,
    media_cache: MediaCache | None = None,
) -> Path | None:
    cleaned = strip_code_blocks_and_markdown_for_tts(text).strip() or (text or "").strip()
    if not cleaned:
        return None

    cache = media_cache if media_cache is not None else get_media_cache()
    voices_to_try = [voice] if voice else list(DEFAULT_VOICES)
    primary_voice = voices_to_try[0]
    key = _cinema_act_key(course_id, cleaned, primary_voice, shared_cloud=cache.is_shared_cloud)

    cached_bytes = cache.get_bytes(key)
    if cached_bytes:
        return cache.materialize_path(key, data=cached_bytes)

    tmp_path = _temp_synth_path("brotal_cinema_tts")
    for candidate_voice in voices_to_try:
        try:
            await _run_edge_tts(cleaned, candidate_voice, tmp_path)
            if tmp_path.is_file() and tmp_path.stat().st_size > 0:
                audio_bytes = tmp_path.read_bytes()
                tmp_path.unlink(missing_ok=True)
                cache.put_bytes(key, audio_bytes, content_type="audio/mpeg")
                return cache.materialize_path(key, data=audio_bytes)
            tmp_path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001 - degradacion silenciosa por acto si falla red/edge-tts
            tmp_path.unlink(missing_ok=True)
            continue

    return None


async def synthesize_cinema_act_audios(
    course_id: str,
    texts: list[str],
    voice: str | None = None,
    media_cache: MediaCache | None = None,
) -> list[Path | None]:
    """Sintetiza en paralelo los mini-MP3 de cada acto de Modo Cine, devolviendo None por acto fallido."""
    if not texts:
        return []
    raw_results = await asyncio.gather(
        *(_synthesize_single_cinema_act(course_id, text, voice=voice, media_cache=media_cache) for text in texts),
        return_exceptions=True,
    )
    return [res if isinstance(res, Path) else None for res in raw_results]
