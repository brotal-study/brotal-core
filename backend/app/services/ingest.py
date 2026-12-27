"""Ingesta local de apuntes BYOF (PDF, PPTX, DOCX, MD, TXT) -> FTS5 -> Arbol de Estudio (v1.0).

Contrato:
- Extrae texto por pagina / diapositiva / seccion sin PyTorch.
- Indexa cada seccion en `local_chunks_fts` (SQLite FTS5).
- Usa `ai_router.py` para generar un arbol real de 6..12 nodos (`theory` + `practice`) con historias
  conversadas continuas (sin listas secas) y `eval_prompts` con `rubric_points`.
- Si no hay API key externa o el LLM devuelve menos de 6 nodos, completa/construye un arbol valido de
  6..12 nodos a partir de los chunks reales extraidos para que nunca falle offline.
- Guarda el ramo como `active` en SQLite listo para estudiar al instante.
- Los archivos originales nunca se guardan en pack_metadata_json ni se exportan en un Course Pack.
"""
from __future__ import annotations

import io
import json
import logging
import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from app.cloud.cache import (
    INGEST_PIPELINE_VERSION,
    compute_ingest_cache_key,
    get_ai_artifact_cache,
    put_ai_artifact_cache,
)
from app.cloud.quota import get_active_quota_context
from app.config import is_cloud_mode, provider_models
from app.db.adapter import DbConnection, DbRowLike
from app.db.chunk_store import ChunkSearchStore
from app.schemas.pack import CoursePack, PackMetadata
from app.services import ai_router
from app.services.ai_router import (
    ALL_VALID_CHALLENGE_TYPES,
    LANGUAGE_CHALLENGE_TYPES,
    MATH_CHALLENGE_TYPES,
    AiProviderError,
    _fallback_language_story_examples,
    _fallback_story_code_block,
    explanation_style_instruction,
    extract_json_object,
    finalize_eval_prompts,
    looks_like_code_in_step_derivation,
    normalize_language_interaction_data,
    question_style_instruction,
    sanitize_code_prompt,
    sanitize_dictation_question,
)
from app.services.math_verifier import (
    normalize_eval_prompt_latex,
    normalize_latex_delimiters,
)
from app.services.pack_manager import (
    append_nodes_to_course,
    install_pack,
    resolve_course_row,
)

logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {".pdf", ".pptx", ".docx", ".md", ".txt"}
_CODE_LANGUAGES = ("java", "sql", "python", "c", "r")
_ALL_PROMPT_LANGUAGES = ("java", "sql", "python", "c", "r", "en", "text")
_SEPARATOR_LINE_RE = re.compile(r"(?m)^\s*(?:[-*_]{3,}|={3,})\s*$")


@dataclass
class ExtractedChunk:
    source_file: str
    section_title: str
    content: str


_JAVA_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"\bpublic\s+class\b", re.IGNORECASE), 4),
    (re.compile(r"\b(?:public|private|protected)\s+static\s+void\s+main\b", re.IGNORECASE), 5),
    (re.compile(r"\bvoid\s+main\b", re.IGNORECASE), 3),
    (re.compile(r"\bextends\s+[A-Z]\w*"), 3),
    (re.compile(r"\bimplements\s+[A-Z]\w*"), 3),
    (re.compile(r"@Override\b"), 4),
    (re.compile(r"\bSystem\.out\.print"), 4),
    (re.compile(r"\btry\s*\{"), 3),
    (re.compile(r"\bcatch\s*\("), 3),
    (re.compile(r"\b(?:ArrayList|HashMap|LinkedList|List|Map)<"), 3),
    (re.compile(r"\b(?:java|jvm|inf2236)\b", re.IGNORECASE), 3),
]

_SQL_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"\bSELECT\b[\s\S]{1,120}\bFROM\b", re.IGNORECASE), 5),
    (re.compile(r"\bCREATE\s+TABLE\b", re.IGNORECASE), 5),
    (re.compile(r"\bINSERT\s+INTO\b", re.IGNORECASE), 4),
    (re.compile(r"\b(?:INNER|LEFT|RIGHT)\s+JOIN\b", re.IGNORECASE), 4),
    (re.compile(r"\bGROUP\s+BY\b", re.IGNORECASE), 3),
    (re.compile(r"\bPRIMARY\s+KEY\b", re.IGNORECASE), 3),
    (re.compile(r"\bFOREIGN\s+KEY\b", re.IGNORECASE), 3),
    (re.compile(r"\b(?:sql|postgresql|mysql|sqlite|base\s+de\s+datos|bases\s+de\s+datos)\b", re.IGNORECASE), 4),
]

_PYTHON_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"(?m)^\s*def\s+[a-zA-Z_]\w*\s*\("), 5),
    (re.compile(r"\bdef\s+[a-zA-Z_]\w*\s*\("), 3),
    (re.compile(r"\b__init__\s*\("), 5),
    (re.compile(r"\bself\.[a-zA-Z_]\w*"), 4),
    (re.compile(r"(?m)^\s*elif\s+.+:"), 4),
    (re.compile(r"\bpython\b", re.IGNORECASE), 4),
]

_C_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"#include\s*<[\w.]+>"), 5),
    (re.compile(r"\bint\s+main\s*\("), 4),
    (re.compile(r"\b(?:printf|scanf|malloc|free|sizeof)\s*\("), 4),
    (re.compile(r"\btypedef\s+struct\b"), 4),
    (re.compile(r"\b(?:lenguaje\s+c|c\+\+|punteros\s+en\s+c)\b", re.IGNORECASE), 4),
]

_R_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"(?:[a-zA-Z_][\w.]*\s*<-\s*|\s<-\s)"), 4),
    (re.compile(r"\bggplot2?\b|\bggplot\s*\("), 5),
    (re.compile(r"\bdata\.frame\s*\("), 5),
    (re.compile(r"\b(?:rnorm|dnorm|pnorm|qnorm|rbinom|rpois|runif|rexp|rt|rchisq|set\.seed)\s*\("), 5),
    (re.compile(r"\bsummary\s*\("), 3),
    (
        re.compile(
            r"\b(?:lm|glm|aov|t\.test|chisq\.test|cor\.test|shapiro\.test|read\.csv|tibble|library|install\.packages)\s*\("
        ),
        4,
    ),
    (re.compile(r"```\s*(?:r|rlang)\b", re.IGNORECASE), 5),
    (re.compile(r"%>%|\baes\s*\("), 4),
    (
        re.compile(
            r"\b(?:rstudio|tidyverse|dplyr|lenguaje\s+r|con\s+r|estad[ií]stica\s+computacional\s+con\s+r|inf2121)\b",
            re.IGNORECASE,
        ),
        4,
    ),
]

_GENERIC_CODE_TITLE_RE = re.compile(
    r"\b(?:programaci[oó]n|algoritmos?|estructuras?\s+de\s+datos|bases?\s+de\s+datos|java|sql|python|poo|orientada\s+a\s+objetos|rstudio|lenguaje\s+r|con\s+r)\b",
    re.IGNORECASE,
)

_ENGLISH_CODE_RE = re.compile(r"^(?:ING|ENG|ENGL|EFL|ESL)[-_\s]*\d+[A-Z0-9-]*$", re.IGNORECASE)
_ENGLISH_TITLE_RE = re.compile(
    r"\b(?:ingl[eé]s|english|efl|esl|toefl|ielts|grammar\s*(?:&|and)\s*vocabulary|idioma\s+ingl[eé]s)\b",
    re.IGNORECASE,
)
_ENGLISH_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"\b(?:grammar|vocabulary)\b", re.IGNORECASE), 4),
    (
        re.compile(
            r"\b(?:present\s+simple|simple\s+present|present\s+continuous|past\s+simple|simple\s+past|present\s+perfect)\b",
            re.IGNORECASE,
        ),
        5,
    ),
    (re.compile(r"\b(?:verb\s+to\s+be|there\s+is|there\s+are|do\s*/\s*does|don't|doesn't)\b", re.IGNORECASE), 4),
    (
        re.compile(
            r"\b(?:quantifiers?|countable|uncountable|adverbs?\s+of\s+frequency|prepositions?\s+of\s+(?:time|place)|possessive\s+adjectives?)\b",
            re.IGNORECASE,
        ),
        4,
    ),
    (re.compile(r"\b(?:listening|speaking|reading\s+comprehension|writing\s+task|daily\s+routine)\b", re.IGNORECASE), 3),
    (re.compile(r"\bunit\s+[1-9]\b", re.IGNORECASE), 2),
    (re.compile(r"\b(?:fill\s+in\s+the\s+blanks?|complete\s+the\s+sentences?)\b", re.IGNORECASE), 3),
]

_MATH_CODE_RE = re.compile(
    r"^(?:(?:MAT|FIS|EST|ECO|FIN)[-_\s]*\d+[A-Z0-9-]*|INF313[26]|INF2121)$",
    re.IGNORECASE,
)
_MATH_TITLE_RE = re.compile(
    r"\b(?:"
    r"c[aá]lculo|[aá]lgebra(?:\s+lineal)?|ecuaciones?\s+diferenciales?|matem[aá]ticas?(?:\s+discretas?)?"
    r"|f[ií]sica|mec[aá]nica|electromagnetismo|termodin[aá]mica"
    r"|econom[ií]a|finanzas|ingenier[ií]a\s+econ[oó]mica|evaluaci[oó]n\s+de\s+proyectos"
    r"|optimizaci[oó]n|investigaci[oó]n\s+de\s+operaciones|programaci[oó]n\s+lineal"
    r"|probabilidades?|estad[ií]stica|inferencia\s+estad[ií]stica|m[eé]todos?\s+num[eé]ricos?|an[aá]lisis\s+num[eé]rico"
    r")\b",
    re.IGNORECASE,
)
_MATH_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"\$\$[\s\S]{2,}?\$\$"), 5),
    (
        re.compile(
            r"\\(?:frac|dfrac|int|sum|prod|lim|sqrt|partial|nabla|infty|begin\{(?:aligned|matrix|pmatrix|bmatrix|cases)\})"
        ),
        5,
    ),
    # Acronimos financieros en mayuscula exacta para evitar falsos positivos (ej. verbo "van" en espanol)
    (re.compile(r"\b(?:VAN|TIR|NPV|IRR|WACC|CAPM)\b"), 4),
    (
        re.compile(
            r"\b(?:tasa\s+de\s+descuento|valor\s+actual\s+neto|tasa\s+interna\s+de\s+retorno|flujo\s+de\s+caja|amortizaci[oó]n|inter[eé]s\s+compuesto|anualidad)\b",
            re.IGNORECASE,
        ),
        4,
    ),
    (
        re.compile(
            r"\b(?:derivada|integral|l[ií]mite|matriz|determinante|autovalor|eigenvalor|vector\s+propio|gradiente|jacobiano|hessiano|laplace|fourier|taylor)\b",
            re.IGNORECASE,
        ),
        3,
    ),
    (
        re.compile(
            r"\b(?:varianza|desviaci[oó]n\s+est[aá]ndar|esperanza\s+matem[aá]tica|distribuci[oó]n\s+(?:normal|binomial|poisson|exponencial|chi|t\s+de\s+student)|prueba\s+de\s+hip[oó]tesis|hip[oó]tesis\s+nula|p-?valor|intervalo\s+de\s+confianza|regresi[oó]n\s+lineal|covarianza|correlaci[oó]n|teorema\s+de\s+bayes)\b",
            re.IGNORECASE,
        ),
        3,
    ),
    (
        re.compile(
            r"\b(?:simplex|programaci[oó]n\s+lineal|funci[oó]n\s+objetivo|restricciones?\s+lineales?|dualidad|lagrangiano|multiplicadores?\s+de\s+lagrange|kkt|condiciones?\s+de\s+optimalidad|maximizar|minimizar\s+sujeto\s+a)\b",
            re.IGNORECASE,
        ),
        4,
    ),
    (
        re.compile(
            r"\b(?:fuerza\s+neta|aceleraci[oó]n|cinem[aá]tica|din[aá]mica|ley\s+de\s+(?:newton|ohm|coulomb|faraday|gauss|kirchhoff)|campo\s+el[eé]ctrico|campo\s+magn[eé]tico|energ[ií]a\s+cin[eé]tica|trabajo\s+mec[aá]nico|momento\s+lineal|torque)\b",
            re.IGNORECASE,
        ),
        3,
    ),
    (re.compile(r"(?:^|[\s(])(?:f'\(x\)|dy/dx|df/dx|E\[[A-Z]\]|Var\([A-Z]\)|P\([A-Z]\s*[=<>≤≥])"), 4),
]


def detect_engine_type(
    course_code: str,
    title: str,
    chunks: list[ExtractedChunk] | list[Any],
) -> tuple[str, str]:
    """Detecta de forma liviana ('language_studio', 'en'), ('code_lab', lang), ('math_lab', lang) o ('concept_tree', 'text')."""
    clean_code = course_code.strip()
    clean_title = title.strip()
    header_text = f"{clean_code} {clean_title}".strip()
    chunk_parts: list[str] = []
    for ch in chunks[:40]:
        if isinstance(ch, ExtractedChunk):
            chunk_parts.append(f"{ch.section_title}\n{ch.content[:1500]}")
        elif isinstance(ch, dict):
            chunk_parts.append(f"{ch.get('section_title', '')}\n{str(ch.get('content', ''))[:1500]}")
        else:
            chunk_parts.append(str(ch)[:1500])

    body_text = "\n".join(chunk_parts)
    combined = f"{header_text}\n{body_text}"

    has_english_title = bool(_ENGLISH_TITLE_RE.search(clean_title))
    has_english_code = bool(_ENGLISH_CODE_RE.match(clean_code)) and (
        "ingenier" not in clean_title.lower() or has_english_title
    )
    english_score = 0
    for pat, weight in _ENGLISH_PATTERNS:
        matches = len(pat.findall(combined))
        if matches:
            english_score += weight * min(matches, 4)
        if pat.search(header_text):
            english_score += weight * 2

    has_math_code = bool(_MATH_CODE_RE.match(clean_code))
    has_math_title = bool(_MATH_TITLE_RE.search(clean_title))
    math_score = 0
    for pat, weight in _MATH_PATTERNS:
        matches = len(pat.findall(combined))
        if matches:
            math_score += weight * min(matches, 4)
        if pat.search(header_text):
            math_score += weight * 2

    scores: dict[str, int] = {"java": 0, "sql": 0, "python": 0, "c": 0, "r": 0}
    body_scores: dict[str, int] = {"java": 0, "sql": 0, "python": 0, "c": 0, "r": 0}

    lang_pattern_groups: tuple[tuple[str, list[tuple[re.Pattern[str], int]]], ...] = (
        ("java", _JAVA_PATTERNS),
        ("sql", _SQL_PATTERNS),
        ("python", _PYTHON_PATTERNS),
        ("c", _C_PATTERNS),
        ("r", _R_PATTERNS),
    )
    for lang_key, patterns in lang_pattern_groups:
        for pat, weight in patterns:
            matches = len(pat.findall(combined))
            if matches:
                scores[lang_key] += weight * min(matches, 4)
            if pat.search(header_text):
                scores[lang_key] += weight * 2
            body_matches = len(pat.findall(body_text))
            if body_matches:
                body_scores[lang_key] += weight * min(body_matches, 4)

    best_lang, best_score = max(scores.items(), key=lambda kv: kv[1])
    best_body_lang, best_body_code_score = max(body_scores.items(), key=lambda kv: kv[1])
    has_title_signal = bool(_GENERIC_CODE_TITLE_RE.search(header_text))
    has_body_title_signal = len(_GENERIC_CODE_TITLE_RE.findall(body_text)) >= 2

    if has_english_code or has_english_title or (
        english_score >= 6 and english_score > best_score and english_score > math_score and not has_title_signal
    ):
        return ("language_studio", "en")

    # Regla de precedencia cuantitativa (v1.6.0-polish):
    # 1. Ramos explicitamente de Estadistica, Probabilidad, Matematica, Calculo, Algebra, Fisica, Economia,
    #    Finanzas u Optimizacion (por codigo MAT/FIS/EST/ECO/FIN/INF2121/INF3132/INF3136 o titulo) -> math_lab,
    #    preservando el lenguaje auxiliar ('r', 'python', etc.) si el cuerpo contiene codigo real.
    if has_math_code or has_math_title:
        return ("math_lab", best_body_lang if best_body_code_score >= 3 else "text")

    # 2. Ramos de programacion/CS con senales fuertes de codigo real en el cuerpo -> code_lab.
    if best_body_code_score >= 6:
        return ("code_lab", best_body_lang)

    # 3. Ramos sin codigo/titulo cuantitativo explicito pero con densidad matematica >= 6 -> math_lab.
    if math_score >= 6:
        body_has_code = best_body_code_score >= 4 or (
            best_body_code_score >= 3 and _text_contains_code_signals(body_text, best_body_lang)
        )
        return ("math_lab", best_body_lang if body_has_code else "text")

    if best_score >= 4 or has_title_signal or (best_score >= 3 and has_body_title_signal):
        if best_score == 0:
            low_header = header_text.lower()
            if "sql" in low_header or "base de datos" in low_header or "bases de datos" in low_header:
                best_lang = "sql"
            elif "python" in low_header:
                best_lang = "python"
            elif re.search(r"\b(?:rstudio|lenguaje\s+r|con\s+r)\b", low_header):
                best_lang = "r"
            elif "estructura de datos" in low_header or "estructuras de datos" in low_header:
                best_lang = "c" if " c " in f" {low_header} " else "java"
            else:
                best_lang = "java"
        return ("code_lab", best_lang)

    return ("concept_tree", "text")


_CODE_SNIPPET_SYNTAX_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    "java": [
        re.compile(r"\b(?:public|private|protected)\s+(?:class|interface|void|static)\b"),
        re.compile(r"\bclass\s+[A-Z]\w*"),
        re.compile(r"\b(?:extends|implements)\s+[A-Z]\w*"),
        re.compile(r"@Override\b|System\.out\.print|\btry\s*\{|\bcatch\s*\("),
    ],
    "sql": [
        re.compile(r"\bSELECT\b[\s\S]{1,120}\bFROM\b", re.IGNORECASE),
        re.compile(r"\b(?:CREATE\s+TABLE|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|GROUP\s+BY)\b", re.IGNORECASE),
    ],
    "python": [
        re.compile(r"(?m)^\s*def\s+[a-zA-Z_]\w*\s*\("),
        re.compile(r"\b(?:def\s+\w+\s*\(|class\s+\w+\s*[:(]|import\s+\w+|from\s+\w+\s+import|__init__\s*\()"),
    ],
    "c": [
        re.compile(r"#include\s*<[\w.]+>"),
        re.compile(r"\b(?:int\s+main\s*\(|printf\s*\(|scanf\s*\(|malloc\s*\(|typedef\s+struct\b)"),
    ],
    "r": [
        re.compile(r"(?:[a-zA-Z_][\w.]*\s*<-\s*|\s<-\s)"),
        re.compile(r"\b(?:ggplot|data\.frame|rnorm|dnorm|pnorm|qnorm|rbinom|rpois|runif|summary|lm|glm|t\.test|read\.csv|library)\s*\("),
        re.compile(r"%>%"),
    ],
}

_EXPLICIT_CODE_EXERCISE_RE = re.compile(
    r"(?:```[a-zA-Z0-9+#_-]*\n[\s\S]{10,}?```|\b(?:implementa\s+(?:un|una|el|la)\s+(?:funci[oó]n|m[eé]todo|clase|consulta|script|algoritmo)|escribe\s+(?:un|una|el|la)\s+(?:funci[oó]n|consulta|c[oó]digo|script)|corrige\s+el\s+(?:bug|c[oó]digo|error\s+en\s+el\s+c[oó]digo))\b)",
    re.IGNORECASE,
)


def _text_contains_code_signals(text: str, language: str = "java") -> bool:
    """Devuelve True si el texto/chunk contiene codigo real o ejercicios de implementacion."""
    raw = (text or "").strip()
    if not raw:
        return False
    if _EXPLICIT_CODE_EXERCISE_RE.search(raw):
        return True
    lang_key = language if language in _CODE_SNIPPET_SYNTAX_PATTERNS else None
    patterns_to_check = (
        _CODE_SNIPPET_SYNTAX_PATTERNS[lang_key]
        if lang_key is not None
        else [p for plist in _CODE_SNIPPET_SYNTAX_PATTERNS.values() for p in plist]
    )
    return any(pat.search(raw) for pat in patterns_to_check)


def _classify_ingest_error(exc: Exception) -> str:
    """Resume de forma legible la causa exacta de una excepcion en ingesta."""
    msg = str(exc).strip()
    low = msg.lower()
    if "429" in low or "rate limit" in low or "too many requests" in low or "quota" in low:
        kind = "rate_limit_429"
    elif "timeout" in low or "timed out" in low:
        kind = "timeout"
    elif "api key" in low or "401" in low or "403" in low or "unauthorized" in low or "ningun proveedor" in low:
        kind = "auth_or_no_provider"
    elif isinstance(exc, json.JSONDecodeError) or "json" in low:
        kind = "invalid_or_truncated_json"
    else:
        kind = type(exc).__name__
    short_msg = msg[:180] if msg else type(exc).__name__
    return f"{kind}: {short_msg}"


_TRAILING_CONNECTOR_RE = re.compile(
    r"\s+(?:y|e|o|u|de|del|la|el|los|las|en|con|por|para|al|a|and|of|in|for|with|to|the)$",
    re.IGNORECASE,
)


def _strip_accents(text: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", text or "") if unicodedata.category(ch) != "Mn"
    )


def _normalize_title_key(title: str) -> str:
    folded = _strip_accents(title).lower()
    folded = re.sub(r"[^a-z0-9]+", " ", folded)
    return re.sub(r"\s+", " ", folded).strip()


def _truncate_clean(text: str, max_len: int) -> str:
    """Trunca `text` a <= `max_len` caracteres cortando en limite de palabra (nunca a mitad de palabra)."""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if max_len <= 0 or len(cleaned) <= max_len:
        return cleaned
    if cleaned[max_len].isspace() or cleaned[max_len] in ",;:.!?)]}":
        candidate = cleaned[:max_len].rstrip(" ,;:-·/(")
    else:
        cut = cleaned.rfind(" ", 0, max_len)
        if cut > 0:
            candidate = cleaned[:cut].rstrip(" ,;:-·/(")
        else:
            candidate = cleaned[:max_len].rstrip(" ,;:-·/(")
    if candidate:
        trimmed = _TRAILING_CONNECTOR_RE.sub("", candidate).rstrip(" ,;:-·/(")
        if len(trimmed) >= 8:
            candidate = trimmed
    return candidate or cleaned[:max_len]


def _node_block_key(node: dict[str, Any]) -> str:
    nid = str(node.get("id") or "").strip()
    m_id = re.match(r"^(B\d+)_", nid, re.IGNORECASE)
    if m_id:
        return m_id.group(1).upper()
    blk = str(node.get("block") or "").strip()
    m_blk = re.match(r"^(Bloque\s+\d+)", blk, re.IGNORECASE)
    if m_blk:
        return _strip_accents(m_blk.group(1)).lower()
    return _normalize_title_key(blk)


_LANGUAGE_SCOPE_FAMILIES: list[tuple[str, re.Pattern[str]]] = [
    ("quantifiers/contables", re.compile(r"\b(?:quantifiers?|countable|uncountable|how\s+much|how\s+many|some\s*/\s*any|a\s+lot\s+of)\b", re.IGNORECASE)),
    ("there is/are", re.compile(r"\b(?:there\s+is|there\s+are|there\s+isn'?t|there\s+aren'?t)\b", re.IGNORECASE)),
    ("present continuous", re.compile(r"\b(?:present\s+continuous|present\s+progressive)\b", re.IGNORECASE)),
    ("past simple", re.compile(r"\b(?:past\s+simple|simple\s+past)\b", re.IGNORECASE)),
    ("have got", re.compile(r"\b(?:have\s+got|has\s+got|haven'?t\s+got|hasn'?t\s+got)\b", re.IGNORECASE)),
    ("possessives", re.compile(r"\b(?:possessive\s+adjectives?|possessive\s+pronouns?|genitivo\s+saj[oó]n)\b", re.IGNORECASE)),
]

_CODE_SCOPE_FAMILIES: list[tuple[str, re.Pattern[str]]] = [
    ("SQL JOIN", re.compile(r"\b(?:inner|left|right|full|cross)\s+join\b|\bjoin\s+\w+\s+on\b", re.IGNORECASE)),
    ("SQL GROUP BY/HAVING", re.compile(r"\b(?:group\s+by|having)\b", re.IGNORECASE)),
    ("try/catch/excepciones", re.compile(r"\b(?:try\s*\{|catch\s*\(|throws\b|try/catch|checked\s+exception)\b", re.IGNORECASE)),
    ("herencia/@Override", re.compile(r"\b(?:@Override|extends\s+[A-Z]\w*|implements\s+[A-Z]\w*|super\s*\()\b")),
    ("concurrencia", re.compile(r"\b(?:synchronized|ExecutorService|CompletableFuture)\b")),
]

_MATH_SCOPE_FAMILIES: list[tuple[str, re.Pattern[str]]] = [
    ("Z-score / estandarización", re.compile(r"\b(?:z[\s-]*score|puntaje\s+z|estandarizaci[oó]n\s+z|tipificaci[oó]n|scale\s*\()\b", re.IGNORECASE)),
    ("normalización Min-Max", re.compile(r"\b(?:min[\s-]*max|escalado\s+min[\s-]*max|normalizaci[oó]n\s+min[\s-]*max)\b", re.IGNORECASE)),
    ("Tukey / IQR", re.compile(r"\b(?:tukey|iqr|rango\s+intercuart[ií]lico|1\.5\s*(?:\*|\\times|x)\s*iqr|cercas?\s+de\s+tukey)\b", re.IGNORECASE)),
    ("entropía / Shannon", re.compile(r"\b(?:entrop[ií]a|shannon|ganancia\s+de\s+informaci[oó]n|information\s+gain)\b", re.IGNORECASE)),
    ("regresión lineal / MCO", re.compile(r"\b(?:regresi[oó]n\s+lineal|m[ií]nimos\s+cuadrados|coeficiente\s+de\s+determinaci[oó]n|\blm\s*\()\b", re.IGNORECASE)),
    ("teorema de Bayes", re.compile(r"\b(?:teorema\s+de\s+bayes|probabilidad\s+a\s+posteriori|verosimilitud|likelihood)\b", re.IGNORECASE)),
    ("distribución Binomial", re.compile(r"\b(?:binomial|dbinom|pbinom|qbinom|rbinom)\b", re.IGNORECASE)),
    ("distribución Poisson", re.compile(r"\b(?:poisson|dpois|ppois|qpois|rpois)\b", re.IGNORECASE)),
    ("distribución Exponencial", re.compile(r"\b(?:distribuci[oó]n\s+exponencial|dexp|pexp|qexp|rexp|falta\s+de\s+memoria)\b", re.IGNORECASE)),
    ("distribución Normal / Gaussiana", re.compile(r"\b(?:distribuci[oó]n\s+normal|gaussiana|campana\s+de\s+gauss|dnorm|pnorm|qnorm|rnorm)\b", re.IGNORECASE)),
    ("prueba de hipótesis / p-valor", re.compile(r"\b(?:prueba\s+de\s+hip[oó]tesis|hip[oó]tesis\s+nula|p[\s-]*valor|nivel\s+de\s+significancia|error\s+tipo\s+(?:i|ii|1|2)|t\.test|chisq\.test|shapiro\.test)\b", re.IGNORECASE)),
    ("intervalo de confianza", re.compile(r"\b(?:intervalos?\s+de\s+confianza|margen\s+de\s+error)\b", re.IGNORECASE)),
    ("chi-cuadrado / ANOVA", re.compile(r"\b(?:chi[\s-]*cuadrado|chisq|anova|\baov\s*\()\b", re.IGNORECASE)),
    ("correlación / covarianza", re.compile(r"\b(?:correlaci[oó]n\s+de\s+(?:pearson|spearman)|covarianza|\bcor\.test\s*\()\b", re.IGNORECASE)),
    ("VAN / TIR", re.compile(r"(?:\b(?:valor\s+actual\s+neto|tasa\s+interna\s+de\s+retorno)\b|\b(?:VAN|TIR|WACC|CAPM)\b)")),
    ("Simplex / dualidad / KKT", re.compile(r"\b(?:m[eé]todo\s+simplex|programaci[oó]n\s+lineal|dualidad|lagrangiano|multiplicadores?\s+de\s+lagrange|\bkkt\b)\b", re.IGNORECASE)),
    ("derivadas parciales / integrales", re.compile(r"\b(?:derivadas?\s+parciales?|gradiente|jacobiano|hessiano|integral\s+(?:definida|indefinida|doble|triple)|laplace|fourier|taylor)\b", re.IGNORECASE)),
    ("PCA / clustering", re.compile(r"\b(?:componentes?\s+principales|\bpca\b|k[\s-]*means|clustering|agrupamiento\s+jer[aá]rquico)\b", re.IGNORECASE)),
    ("transformación Box-Cox / logarítmica", re.compile(r"\b(?:box[\s-]*cox|transformaci[oó]n\s+logar[ií]tmica|yeo[\s-]*johnson)\b", re.IGNORECASE)),
    ("imputación / valores faltantes", re.compile(r"\b(?:imputaci[oó]n|valores?\s+faltantes|missing\s+values|na\.rm|is\.na)\b", re.IGNORECASE)),
    ("asimetría / curtosis", re.compile(r"\b(?:asimetr[ií]a|skewness|curtosis|kurtosis)\b", re.IGNORECASE)),
    ("bootstrap / Monte Carlo", re.compile(r"\b(?:bootstrap|remuestreo|monte\s+carlo)\b", re.IGNORECASE)),
]

_GENERIC_SCOPE_WORDS: frozenset[str] = frozenset(
    {
        "de", "del", "la", "el", "los", "las", "un", "una", "unos", "unas", "y", "e", "o", "u",
        "en", "con", "por", "para", "sin", "sobre", "entre", "desde", "hacia", "como", "que",
        "cual", "cuando", "donde", "este", "esta", "estos", "estas", "ese", "esa", "sus", "su",
        "datos", "dato", "valor", "valores", "modelo", "modelos", "funcion", "funciones",
        "variable", "variables", "ejemplo", "ejemplos", "caso", "casos", "calculo", "calculos",
        "metodo", "metodos", "sistema", "sistemas", "proceso", "procesos", "analisis",
        "resultado", "resultados", "media", "promedio", "suma", "total", "lista", "tabla",
        "grafico", "bloque", "taller", "examen", "simulacro", "practica", "practico", "teoria",
        "teorico", "error", "errores", "paso", "pasos", "regla", "reglas", "forma", "tipo",
        "tipos", "nivel", "niveles", "orden", "rango", "escala", "medida", "medidas", "grupo",
        "grupos", "muestra", "muestras", "poblacion", "prueba", "pruebas", "clase", "clases",
        "objeto", "objetos", "codigo", "script", "vector", "vectores", "matriz", "conjunto",
        "cambio", "efecto", "causa", "impacto", "problema", "solucion", "respuesta", "pregunta",
        "concepto", "conceptos", "unidad", "tema", "temas", "parte", "base", "clave", "final",
        "inicial", "mayor", "menor", "nuevo", "nueva", "primero", "segundo", "tercero",
        "correcto", "incorrecto", "valido", "invalido", "integrador", "fundamentos",
        "introduccion", "aplicacion", "aplicaciones", "propiedades", "propiedad", "criterio",
        "criterios", "tecnica", "tecnicas", "herramienta", "herramientas", "auditoria",
        "telemetria", "the", "and", "for", "with", "from", "data", "value", "values", "model",
    }
)


def _extract_distinctive_node_terms(node: dict[str, Any]) -> list[tuple[str, re.Pattern[str]]]:
    """Extrae conceptos/siglas/frases distintivas de un nodo theory para detectar fugas entre bloques."""
    title = str(node.get("title") or "")
    story = str(node.get("story_script") or "")
    bold_spans = re.findall(r"\*\*([^*\n]{3,60})\*\*", story)
    code_spans = re.findall(r"`([^`\n]{3,40})`", story)

    candidates: list[str] = []
    seen_norm: set[str] = set()

    def _add_candidate(raw_term: str) -> None:
        folded = _strip_accents(raw_term).lower().strip(" .,;:()[]{}\"'`")
        folded = re.sub(r"\s+", " ", folded)
        if not folded or folded in seen_norm or folded in _GENERIC_SCOPE_WORDS:
            return
        words = [w for w in re.split(r"[^a-z0-9]+", folded) if w]
        if not words:
            return
        non_generic = [w for w in words if w not in _GENERIC_SCOPE_WORDS and len(w) >= 3]
        if not non_generic:
            return
        # Para frases multi-palabra exigir >= 2 palabras significativas; para 1 token exigir rasgo tecnico distintivo
        if len(words) == 1:
            tok = words[0]
            if len(tok) < 3 or tok.isdigit():
                return
            is_distinctive_single = (
                "-" in raw_term
                or "_" in raw_term
                or "(" in raw_term
                or (raw_term.isupper() and len(tok) >= 3)
            )
            if not is_distinctive_single:
                return
        elif len(non_generic) < 2 and "-" not in raw_term:
            return
        seen_norm.add(folded)
        candidates.append(folded)

    # Frases de titulo y negritas
    for span in [title, *bold_spans]:
        # Partir por conectores de enumeracion (:, ·, y, /)
        for piece in re.split(r"[:·/|]|\s+y\s+", span):
            _add_candidate(piece)
        # Tokens compuestos con guion o siglas tecnicas en mayuscula (ej. Z-score, Min-Max, IQR, OSPF, BGP)
        for special in re.findall(r"\b[A-Za-z0-9]+-[A-Za-z0-9-]+\b|\b[A-Z]{3,6}\b", span):
            _add_candidate(special)

    # Identificadores de funcion/codigo en backticks (ej. scale(), lm(), pbinom())
    for cspan in code_spans:
        for fn in re.findall(r"\b[a-zA-Z_][\w.]{2,20}\s*\(", cspan):
            fn_clean = fn.replace(" ", "")
            fn_name = fn_clean[:-1].lower()
            if fn_name not in _GENERIC_SCOPE_WORDS and fn_name not in ("mean", "sum", "len", "max", "min", "print"):
                folded_fn = _strip_accents(fn_clean).lower()
                if folded_fn not in seen_norm:
                    seen_norm.add(folded_fn)
                    candidates.append(folded_fn)

    compiled: list[tuple[str, re.Pattern[str]]] = []
    for cand in candidates[:18]:
        if cand.endswith("("):
            pat = re.compile(rf"\b{re.escape(cand[:-1])}\s*\(", re.IGNORECASE)
        else:
            escaped = re.escape(cand).replace(r"\ ", r"\s+").replace(r"\-", r"[\s-]+")
            pat = re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", re.IGNORECASE)
        compiled.append((cand, pat))
    return compiled


def _build_parent_grounded_prompts(
    parent_nodes: list[dict[str, Any]],
    *,
    practice_title: str,
    engine_type: str,
    needed: int,
    existing_keys: set[str],
) -> list[dict[str, Any]]:
    """Genera preguntas de respaldo estrictamente ancladas al story_script de los parent_ids del bloque."""
    if needed <= 0 or not parent_nodes:
        return []
    generated: list[dict[str, Any]] = []
    for idx in range(needed):
        parent = parent_nodes[idx % len(parent_nodes)]
        p_title = str(parent.get("title") or practice_title).strip()
        p_story = str(parent.get("story_script") or "")
        # Extraer frase clave real del story_script del padre (sin code blocks)
        clean_story = re.sub(r"```[\s\S]*?```", " ", p_story)
        sentences = [
            re.sub(r"\s+", " ", s).strip()
            for s in re.split(r"(?<=[.!?])\s+|\n+", clean_story)
            if len(s.strip()) >= 24
        ]
        key_idea = _truncate_clean(sentences[0], 140) if sentences else f"Aplica los fundamentos de {p_title}"

        if engine_type == "math_lab" and idx % 2 == 0:
            q_text = (
                f"Planteamiento integrador ({p_title}): a partir de lo estudiado en **{p_title}**, "
                "deriva y justifica paso a paso la expresión o procedimiento formal indicando supuestos y variables."
            )
            item: dict[str, Any] = {
                "id": f"q_fb_{idx + 1}",
                "question": q_text,
                "rubric_points": [
                    f"Plantea correctamente la relación formal de {p_title}",
                    f"Justifica cada paso respetando: {key_idea}",
                ],
                "challenge_type": "step_derivation",
                "language": "text",
                "starter_code": None,
                "interaction_data": {"variables": ["x"]},
            }
        else:
            q_text = (
                f"Análisis aplicado ({p_title}): explica cómo aplicarías **{p_title}** en un caso real del bloque "
                "y qué error de interpretación o supuesto inválido evitarías."
            )
            item = {
                "id": f"q_fb_{idx + 1}",
                "question": q_text,
                "rubric_points": [
                    f"Explica con precisión el mecanismo de {p_title}",
                    f"Conecta con el criterio clave del bloque: {key_idea}",
                ],
                "challenge_type": "concept",
                "language": "en" if engine_type == "language_studio" else "text",
                "starter_code": None,
                "interaction_data": None,
            }

        k = ai_router.normalize_prompt_text(item["question"])
        if k in existing_keys:
            item["question"] = f"{item['question']} (caso {idx + 1})"
            k = ai_router.normalize_prompt_text(item["question"])
        existing_keys.add(k)
        generated.append(item)
    return generated


def _prompt_combined_text(prompt: dict[str, Any]) -> str:
    parts = [
        str(prompt.get("question") or ""),
        " ".join(str(r) for r in (prompt.get("rubric_points") or [])),
        str(prompt.get("starter_code") or ""),
    ]
    idata = prompt.get("interaction_data")
    if isinstance(idata, dict) and idata:
        parts.append(json.dumps(idata, ensure_ascii=False))
    return "\n".join(parts)


def _audit_and_guard_node_scope(
    nodes: list[dict[str, Any]],
    *,
    engine_type: str,
    existing_node_stories: dict[str, str] | None = None,
) -> list[str]:
    """Chequeo post-generacion de alcance para todos los motores (theory + aislamiento entre bloques en practice)."""
    if engine_type == "language_studio":
        families = _LANGUAGE_SCOPE_FAMILIES
    elif engine_type == "code_lab":
        families = _CODE_SCOPE_FAMILIES
    elif engine_type == "math_lab":
        families = _MATH_SCOPE_FAMILIES
    elif engine_type == "concept_tree":
        families = []
    else:
        return []

    node_by_id: dict[str, dict[str, Any]] = {}
    story_by_id: dict[str, str] = dict(existing_node_stories or {})
    for node in nodes:
        nid = str(node.get("id") or "")
        if nid:
            node_by_id[nid] = node
            story_by_id[nid] = "\n".join(
                [
                    str(node.get("title") or ""),
                    str(node.get("summary") or ""),
                    str(node.get("story_script") or ""),
                ]
            )

    theory_nodes = [n for n in nodes if str(n.get("branch") or "theory").lower() == "theory"]
    distinctive_by_theory_id: dict[str, list[tuple[str, re.Pattern[str]]]] = {
        str(n.get("id") or ""): _extract_distinctive_node_terms(n)
        for n in theory_nodes
        if str(n.get("id") or "")
    }

    warnings: list[str] = []
    for node in nodes:
        nid = str(node.get("id") or "")
        title = str(node.get("title") or nid)
        branch = str(node.get("branch") or "theory").lower()
        prompts = list(node.get("eval_prompts") or [])
        if not prompts:
            continue

        if branch == "practice":
            parent_ids = [str(pid) for pid in (node.get("parent_ids") or []) if str(pid)]
            parent_nodes = [node_by_id[pid] for pid in parent_ids if pid in node_by_id]
            parent_texts = [story_by_id.get(pid, "") for pid in parent_ids if story_by_id.get(pid, "").strip()]
            parent_allowed_text = "\n".join(parent_texts)
            parent_allowed_folded = _strip_accents(parent_allowed_text)

            # Determinar bloques permitidos de este nodo practice (desde sus parent_ids o su propio id/block)
            allowed_block_keys = {_node_block_key(pn) for pn in parent_nodes if _node_block_key(pn)}
            own_bk = _node_block_key(node)
            if not allowed_block_keys and own_bk:
                allowed_block_keys.add(own_bk)

            other_block_theories = [
                tn
                for tn in theory_nodes
                if str(tn.get("id") or "") not in set(parent_ids)
                and (not allowed_block_keys or _node_block_key(tn) not in allowed_block_keys)
            ]
            other_blocks_text = "\n".join(
                story_by_id.get(str(tn.get("id") or ""), "") for tn in other_block_theories
            )

            # 1) Familias de dominio ensenadas en OTROS bloques y ausentes en parent_ids
            foreign_families: list[tuple[str, re.Pattern[str]]] = []
            if parent_allowed_text.strip() and other_blocks_text.strip():
                for fam_name, pat in families:
                    if pat.search(other_blocks_text) and not pat.search(parent_allowed_text):
                        foreign_families.append((fam_name, pat))

            # 2) Terminos tecnicos distintivos de OTROS bloques ausentes en parent_ids
            foreign_terms: list[tuple[str, re.Pattern[str]]] = []
            seen_term_labels: set[str] = set()
            if parent_allowed_text.strip():
                for tn in other_block_theories:
                    for term_label, pat in distinctive_by_theory_id.get(str(tn.get("id") or ""), []):
                        if term_label in seen_term_labels:
                            continue
                        if not pat.search(parent_allowed_folded):
                            seen_term_labels.add(term_label)
                            foreign_terms.append((term_label, pat))

            # 3) Compatibilidad con familias ausentes en language_studio / code_lab
            fallback_allowed = "\n".join([story_by_id.get(nid, ""), parent_allowed_text])
            strict_family_check = engine_type in ("language_studio", "code_lab")

            clean_prompts: list[dict[str, Any]] = []
            cross_block_leaked: list[tuple[dict[str, Any], list[str]]] = []
            soft_family_leaked: list[tuple[dict[str, Any], list[str]]] = []

            for prompt in prompts:
                p_text = _prompt_combined_text(prompt)
                p_folded = _strip_accents(p_text)
                leaked_cross: list[str] = []
                for fam_name, pat in foreign_families:
                    if pat.search(p_text):
                        leaked_cross.append(fam_name)
                if not leaked_cross:
                    for term_label, pat in foreign_terms:
                        if pat.search(p_folded):
                            leaked_cross.append(term_label)
                if leaked_cross:
                    cross_block_leaked.append((prompt, leaked_cross))
                    continue

                if strict_family_check and fallback_allowed.strip():
                    soft_fams = [
                        fam_name
                        for fam_name, pat in families
                        if pat.search(p_text) and not pat.search(fallback_allowed)
                    ]
                    if soft_fams:
                        soft_family_leaked.append((prompt, soft_fams))
                clean_prompts.append(prompt)

            if cross_block_leaked:
                all_cross_names = sorted({f for _, fams in cross_block_leaked for f in fams})
                min_required = 1 if len(prompts) <= 2 else min(len(prompts), 3)
                kept = list(clean_prompts)
                if len(kept) < min_required:
                    existing_keys = {
                        ai_router.normalize_prompt_text(str(cp.get("question") or ""))
                        for cp in kept
                    }
                    replacements = _build_parent_grounded_prompts(
                        parent_nodes,
                        practice_title=title,
                        engine_type=engine_type,
                        needed=min_required - len(kept),
                        existing_keys=existing_keys,
                    )
                    kept.extend(replacements)
                if not kept:
                    # Ultimo resguardo para nunca dejar el nodo vacio si parent_nodes no estaba en memoria
                    kept = [cross_block_leaked[0][0]]
                reindexed: list[dict[str, Any]] = []
                for idx, cp in enumerate(kept, start=1):
                    item = dict(cp)
                    item["id"] = f"q{idx}"
                    reindexed.append(item)
                node["eval_prompts"] = reindexed
                msg = (
                    f"Alcance corregido entre bloques en '{title}' ({nid}): se filtraron {len(cross_block_leaked)} "
                    f"pregunta(s) con conceptos de otro bloque ({', '.join(all_cross_names[:6])})."
                )
                logger.warning(msg)
                warnings.append(msg)
            elif soft_family_leaked:
                all_soft_names = sorted({f for _, fams in soft_family_leaked for f in fams})
                for prompt, _fams in soft_family_leaked:
                    rpts = list(prompt.get("rubric_points") or [])
                    kept_rpts = [
                        rp
                        for rp in rpts
                        if not any(pat.search(str(rp)) and not pat.search(fallback_allowed) for _, pat in families)
                    ]
                    if kept_rpts and len(kept_rpts) < len(rpts):
                        prompt["rubric_points"] = kept_rpts
                msg = (
                    f"Alerta de alcance en '{title}' ({nid}): algunas preguntas mencionan temas ausentes "
                    f"en el story_script permitido ({', '.join(all_soft_names)})."
                )
                logger.warning(msg)
                warnings.append(msg)
            continue

        # Branch == "theory"
        allowed_text = story_by_id.get(nid, "")
        if not allowed_text.strip() or not families:
            continue

        # En math_lab solo filtrar si la familia ausente pertenece explicitamente a otro nodo theory
        other_theory_text = ""
        if engine_type == "math_lab":
            other_theory_text = "\n".join(
                story_by_id.get(str(tn.get("id") or ""), "")
                for tn in theory_nodes
                if str(tn.get("id") or "") != nid
            )

        clean_theory_prompts: list[dict[str, Any]] = []
        leaked_entries: list[tuple[dict[str, Any], list[str]]] = []

        for prompt in prompts:
            p_text = _prompt_combined_text(prompt)
            leaked_fams = [
                fam_name
                for fam_name, pat in families
                if pat.search(p_text)
                and not pat.search(allowed_text)
                and (engine_type != "math_lab" or (bool(other_theory_text) and bool(pat.search(other_theory_text))))
            ]
            if leaked_fams:
                leaked_entries.append((prompt, leaked_fams))
            else:
                clean_theory_prompts.append(prompt)

        if not leaked_entries:
            continue

        all_leaked_names = sorted({f for _, fams in leaked_entries for f in fams})
        if clean_theory_prompts:
            reindexed_t: list[dict[str, Any]] = []
            for idx, cp in enumerate(clean_theory_prompts, start=1):
                item = dict(cp)
                item["id"] = f"q{idx}"
                reindexed_t.append(item)
            node["eval_prompts"] = reindexed_t
            msg = (
                f"Alcance corregido en '{title}' ({nid}): se descartaron {len(leaked_entries)} "
                f"pregunta(s) fuera del story_script ({', '.join(all_leaked_names)})."
            )
            logger.warning(msg)
            warnings.append(msg)
        else:
            for prompt, _fams in leaked_entries:
                rpts = list(prompt.get("rubric_points") or [])
                kept_rpts = [
                    rp
                    for rp in rpts
                    if not any(pat.search(str(rp)) and not pat.search(allowed_text) for _, pat in families)
                ]
                if kept_rpts and len(kept_rpts) < len(rpts):
                    prompt["rubric_points"] = kept_rpts
            msg = (
                f"Alerta de alcance en '{title}' ({nid}): algunas preguntas mencionan temas ausentes "
                f"en el story_script permitido ({', '.join(all_leaked_names)})."
            )
            logger.warning(msg)
            warnings.append(msg)

    return warnings


def _deduplicate_node_titles(nodes: list[dict[str, Any]]) -> list[str]:
    """Desambigua deterministicamente titulos duplicados entre bloques usando foco de parent_ids o bloque."""
    by_norm: dict[str, list[dict[str, Any]]] = {}
    node_by_id = {str(n.get("id") or ""): n for n in nodes if str(n.get("id") or "")}
    for node in nodes:
        key = _normalize_title_key(str(node.get("title") or ""))
        if key:
            by_norm.setdefault(key, []).append(node)

    used_keys: set[str] = {k for k, grp in by_norm.items() if len(grp) == 1}
    warnings: list[str] = []

    for norm_key, group in by_norm.items():
        if len(group) < 2:
            continue
        for pos, node in enumerate(group, start=1):
            base_title = str(node.get("title") or "").strip()
            focus = ""
            for pid in node.get("parent_ids") or []:
                pnode = node_by_id.get(str(pid))
                if pnode is not None:
                    raw_pt = re.sub(r"^Bloque\s+\d+\s*[·:\-]\s*", "", str(pnode.get("title") or "").strip(), flags=re.IGNORECASE)
                    if raw_pt and _normalize_title_key(raw_pt) != norm_key:
                        focus = _truncate_clean(raw_pt, 36)
                        break
            if not focus:
                blk = str(node.get("block") or "").strip()
                blk_clean = re.sub(r"\s*[·:\-]\s*(?:Pr[aá]ctica(?:\s+Integradora)?|Fundamentos)\s*$", "", blk, flags=re.IGNORECASE).strip()
                focus = _truncate_clean(blk_clean or blk or f"Bloque {pos}", 32)

            candidate = f"{_truncate_clean(base_title, 56)} · {focus}" if focus else f"{base_title} ({pos})"
            cand_key = _normalize_title_key(candidate)
            if cand_key in used_keys:
                blk_tag = _node_block_key(node).upper() or f"Parte {pos}"
                candidate = f"{_truncate_clean(base_title, 52)} · {focus} ({blk_tag})"
                cand_key = _normalize_title_key(candidate)
                suffix_n = pos + 1
                while cand_key in used_keys:
                    candidate = f"{_truncate_clean(base_title, 52)} ({suffix_n})"
                    cand_key = _normalize_title_key(candidate)
                    suffix_n += 1
            used_keys.add(cand_key)
            node["title"] = candidate
        warnings.append(f"Se desambiguaron {len(group)} títulos duplicados para '{group[0].get('title', '').split(' · ')[0]}'.")
    return warnings


def _normalize_nodes_latex(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normaliza delimitadores LaTeX (`\\(...\\)` / `\\[...\\]` -> `$...$` / `$$...$$`) antes de persistir."""
    for node in nodes:
        if isinstance(node.get("story_script"), str):
            node["story_script"] = normalize_latex_delimiters(node["story_script"])
        if isinstance(node.get("summary"), str):
            node["summary"] = normalize_latex_delimiters(node["summary"])
        if isinstance(node.get("eval_prompts"), list):
            node["eval_prompts"] = [
                normalize_eval_prompt_latex(p) if isinstance(p, dict) else p
                for p in node["eval_prompts"]
            ]
    return nodes


def _infer_existing_course_language(
    conn: DbConnection,
    existing_row: DbRowLike,
    *,
    user_id: str = "local",
) -> str | None:
    """Infiere el lenguaje dominante real de un ramo existente antes de caer al fallback Java."""
    row_keys = set(existing_row.keys())
    if "dominant_language" in row_keys:
        persisted = str(existing_row["dominant_language"] or "").strip().lower()
        if persisted in _CODE_LANGUAGES:
            return persisted

    if "pack_metadata_json" in row_keys and existing_row["pack_metadata_json"]:
        try:
            meta = json.loads(existing_row["pack_metadata_json"])
            if isinstance(meta, dict):
                meta_lang = str(meta.get("dominant_language") or "").strip().lower()
                if meta_lang in _CODE_LANGUAGES:
                    return meta_lang
        except json.JSONDecodeError:
            pass

    node_rows = conn.execute(
        "SELECT eval_prompts_json, story_script FROM course_nodes WHERE user_id = ? AND course_id = ?;",
        (user_id, existing_row["id"]),
    ).fetchall()
    lang_counts: Counter[str] = Counter()
    fence_counts: Counter[str] = Counter()
    for nr in node_rows:
        try:
            prompts = json.loads(nr["eval_prompts_json"] or "[]")
        except json.JSONDecodeError:
            prompts = []
        if isinstance(prompts, list):
            for p in prompts:
                if not isinstance(p, dict):
                    continue
                pl = str(p.get("language") or "").strip().lower()
                if pl in ("cpp", "c++"):
                    pl = "c"
                elif pl in ("rlang", "r-lang", "rstudio"):
                    pl = "r"
                if pl in _CODE_LANGUAGES:
                    lang_counts[pl] += 1
        story = str(nr["story_script"] or "")
        for m in re.finditer(r"```\s*(java|sql|python|py|c|cpp|c\+\+|r|rlang)\b", story, flags=re.IGNORECASE):
            fl = m.group(1).lower()
            if fl == "py":
                fl = "python"
            elif fl in ("cpp", "c++"):
                fl = "c"
            elif fl == "rlang":
                fl = "r"
            if fl in _CODE_LANGUAGES:
                fence_counts[fl] += 1

    if lang_counts:
        return lang_counts.most_common(1)[0][0]
    if fence_counts:
        return fence_counts.most_common(1)[0][0]
    return None


def _fallback_starter_code(
    *,
    language: str,
    challenge_type: str,
    node_title: str,
    index: int = 1,
) -> str:
    """Genera un starter_code realista y autocontenido segun lenguaje y tipo de desafio."""
    lang = language if language in _CODE_LANGUAGES else "java"
    clean_cls = re.sub(r"[^a-zA-Z0-9]", "", node_title.title())[:18] or f"Modulo{index}"
    if not clean_cls[0].isalpha():
        clean_cls = f"Clase{clean_cls}"

    if lang == "r":
        if challenge_type == "debug":
            return (
                f"# Caso en R: {node_title}\n"
                "muestra <- c(14.2, 16.5, NA, 18.1, 15.8)\n"
                "# BUG: sin omitir valores faltantes (NA), mean() y sd() propagan NA\n"
                "media_muestral <- mean(muestra)\n"
                "desv_muestral <- sd(muestra)\n"
                "resumen <- data.frame(media = media_muestral, sd = desv_muestral)\n"
                "print(resumen)\n"
            )
        if challenge_type == "trace":
            return (
                f"# Traza en R: {node_title}\n"
                "datos <- data.frame(\n"
                "  grupo = c('A', 'A', 'B', 'B'),\n"
                "  valor = c(10, 14, 20, 26)\n"
                ")\n"
                "datos$ajustado <- ifelse(datos$grupo == 'A', datos$valor * 2, datos$valor - 5)\n"
                "summary(datos$ajustado)\n"
            )
        return "# Implementa tu solución en R aquí"

    if lang == "sql":
        if challenge_type == "debug":
            return (
                f"-- Caso: {node_title}\n"
                "-- BUG: La consulta intenta filtrar una agregacion con WHERE y omite GROUP BY.\n"
                "SELECT c.id_curso, c.nombre, COUNT(i.id_estudiante) AS total_inscritos\n"
                "FROM cursos c\n"
                "INNER JOIN inscripciones i ON c.id_curso = i.id_curso\n"
                "WHERE COUNT(i.id_estudiante) >= 5\n"
                "ORDER BY total_inscritos DESC;"
            )
        if challenge_type == "trace":
            return (
                f"-- Traza SQL: {node_title}\n"
                "SELECT d.nombre_depto, COUNT(e.id) AS activos, AVG(e.puntaje) AS promedio\n"
                "FROM departamentos d\n"
                "LEFT JOIN estudiantes e ON e.depto_id = d.id AND e.activo = 1\n"
                "GROUP BY d.id, d.nombre_depto\n"
                "HAVING COUNT(e.id) >= 0\n"
                "ORDER BY activos DESC;"
            )
        return "-- Implementa tu consulta SQL aquí"

    if lang == "python":
        if challenge_type == "debug":
            return (
                f"# Modulo: {node_title}\n"
                "def procesar_registros(items: list[int], umbral: int = 0) -> list[int]:\n"
                "    # BUG: mutar la lista mientras se itera sobre ella salta elementos\n"
                "    for idx, valor in enumerate(items):\n"
                "        if valor < umbral:\n"
                "            items.remove(valor)\n"
                "    return items\n"
            )
        if challenge_type == "trace":
            return (
                f"# Traza paso a paso: {node_title}\n"
                "def acumular(valores: list[int]) -> dict[str, int]:\n"
                "    estado = {'pares': 0, 'impares': 0}\n"
                "    for v in valores:\n"
                "        clave = 'pares' if v % 2 == 0 else 'impares'\n"
                "        estado[clave] += v\n"
                "    return estado\n\n"
                "print(acumular([2, 3, 4, 5]))\n"
            )
        return "# Implementa tu solución en Python aquí"

    if lang == "c":
        if challenge_type == "debug":
            return (
                f"/* Modulo: {node_title} */\n"
                "#include <stdio.h>\n\n"
                "int sumar_arreglo(const int *arr, int n) {\n"
                "    int total = 0;\n"
                "    /* BUG: condicion de borde i <= n accede fuera de limites */\n"
                "    for (int i = 0; i <= n; i++) {\n"
                "        total += arr[i];\n"
                "    }\n"
                "    return total;\n"
                "}\n"
            )
        if challenge_type == "trace":
            return (
                f"/* Traza de ejecucion: {node_title} */\n"
                "#include <stdio.h>\n\n"
                "int main(void) {\n"
                "    int datos[4] = {10, 20, 30, 40};\n"
                "    int *p = datos;\n"
                "    *(p + 2) += *p;\n"
                "    printf(\"%d %d\\n\", datos[0], datos[2]);\n"
                "    return 0;\n"
                "}\n"
            )
        return "/* Implementa tu solución en C aquí */"

    # Default: Java (INF2236 / POO)
    if challenge_type == "debug":
        return (
            f"// Contexto: {node_title}\n"
            "import java.util.List;\n\n"
            f"public class {clean_cls}Service {{\n"
            "    private int limiteMaximo;\n\n"
            f"    public {clean_cls}Service(int limiteMaximo) {{\n"
            "        // BUG 1: sombreamiento de atributo (falta this.limiteMaximo)\n"
            "        limiteMaximo = limiteMaximo;\n"
            "    }\n\n"
            "    public boolean validarCodigo(String codigo, List<String> registrados) {\n"
            "        // BUG 2: comparacion de Strings con == y posible NullPointerException\n"
            "        for (String actual : registrados) {\n"
            "            if (actual == codigo && actual.length() <= limiteMaximo) {\n"
            "                return true;\n"
            "            }\n"
            "        }\n"
            "        return false;\n"
            "    }\n"
            "}"
        )
    if challenge_type == "trace":
        return (
            f"// Traza de ejecucion en JVM: {node_title}\n"
            "class ComponenteBase {\n"
            "    protected int prioridad = 1;\n"
            "    public int calcular(int factor) {\n"
            "        return prioridad + factor;\n"
            "    }\n"
            "}\n\n"
            f"class {clean_cls} extends ComponenteBase {{\n"
            f"    public {clean_cls}() {{ this.prioridad = 3; }}\n"
            "    @Override\n"
            "    public int calcular(int factor) {\n"
            "        return super.calcular(factor) * 2;\n"
            "    }\n"
            "}\n\n"
            "// ¿Que imprime exactamente este bloque y por que?\n"
            f"ComponenteBase ref = new {clean_cls}();\n"
            "System.out.println(ref.calcular(4));"
        )
    return "// Implementa tu solución en Java aquí"


def _build_fallback_code_lab_prompts(
    *,
    branch: str,
    title: str,
    course_title: str,
    world_metaphor: str,
    question_style: str,
    key_phrases: list[str],
    default_language: str,
    node_index: int = 1,
) -> list[dict[str, Any]]:
    """Construye los eval_prompts de un nodo code_lab combinando teoria + practica de codigo real."""
    lang = default_language if default_language in _CODE_LANGUAGES else "java"
    lang_upper = lang.upper()
    q_concept = _build_fallback_question(
        question_style=question_style,
        title=title,
        course_title=course_title,
        world_metaphor=world_metaphor,
    )

    if branch == "practice":
        p2_key = key_phrases[min(1, len(key_phrases) - 1)][:160]
        return [
            {
                "id": "q1",
                "question": (
                    f"[Debugging {lang_upper}] En este caso práctico de {title}, el siguiente código contiene "
                    "errores de lógica, referencias o invariantes. Corrige directamente el código para que cumpla "
                    "con la especificación."
                ),
                "rubric_points": [
                    f"Corrige los defectos del código aplicando los principios de {title}",
                    key_phrases[0][:160],
                ],
                "challenge_type": "debug",
                "language": lang,
                "starter_code": _fallback_starter_code(
                    language=lang,
                    challenge_type="debug",
                    node_title=title,
                    index=node_index,
                ),
            },
            {
                "id": "q2",
                "question": (
                    f"[Implementación {lang_upper}] Completa el método/consulta para resolver el requerimiento de "
                    f"{title} en {course_title}, respetando validaciones de borde y manejo de errores."
                ),
                "rubric_points": [
                    f"Implementa la lógica completa requerida para {title}",
                    p2_key,
                ],
                "challenge_type": "implement",
                "language": lang,
                "starter_code": _fallback_starter_code(
                    language=lang,
                    challenge_type="implement",
                    node_title=title,
                    index=node_index,
                ),
            },
            {
                "id": "q3",
                "question": (
                    f"[Traza {lang_upper}] Analiza el siguiente bloque sobre {title}, indica su salida exacta "
                    "y explica paso a paso el flujo de ejecución en memoria."
                ),
                "rubric_points": [
                    f"Determina con exactitud la salida y el estado en memoria de {title}",
                    key_phrases[0][:160],
                ],
                "challenge_type": "trace",
                "language": lang,
                "starter_code": _fallback_starter_code(
                    language=lang,
                    challenge_type="trace",
                    node_title=title,
                    index=node_index + 1,
                ),
            },
            {
                "id": "q4",
                "question": (
                    f"[Debugging Integrador {lang_upper}] Diagnostica el error de borde en este módulo de {title} "
                    "y corrige el código preservando los invariantes del sistema."
                ),
                "rubric_points": [
                    f"Identifica la falla de borde y aplica la corrección segura en {title}",
                    p2_key,
                ],
                "challenge_type": "debug",
                "language": lang,
                "starter_code": _fallback_starter_code(
                    language=lang,
                    challenge_type="debug",
                    node_title=f"{title} CasosBorde",
                    index=node_index + 2,
                ),
            },
            {
                "id": "q5",
                "question": (
                    f"[Implementación Integradora {lang_upper}] Diseña una solución completa desde cero para "
                    f"combinar {title} con manejo seguro de datos nulos o vacíos en {course_title}."
                ),
                "rubric_points": [
                    f"Construye una implementación limpia y sin errores de sintaxis en {lang_upper}",
                    key_phrases[0][:160],
                ],
                "challenge_type": "implement",
                "language": lang,
                "starter_code": _fallback_starter_code(
                    language=lang,
                    challenge_type="implement",
                    node_title=f"{title} Integrado",
                    index=node_index + 3,
                ),
            },
            {
                "id": "q6",
                "question": (
                    f"[Traza de Certamen {lang_upper}] Sigue paso a paso la ejecución del fragmento de {title} "
                    "y justifica qué método o consulta se resuelve en cada paso."
                ),
                "rubric_points": [
                    f"Justifica el orden de ejecución y resultado final aplicando {title}",
                    p2_key,
                ],
                "challenge_type": "trace",
                "language": lang,
                "starter_code": _fallback_starter_code(
                    language=lang,
                    challenge_type="trace",
                    node_title=f"{title} Certamen",
                    index=node_index + 4,
                ),
            },
        ]

    second_type = "trace" if node_index % 2 == 1 else "implement"
    second_question = (
        f"[Traza {lang_upper}] Analiza el siguiente fragmento sobre {title}, indica cuál es su salida exacta "
        "y explica paso a paso el flujo de ejecución en memoria."
        if second_type == "trace"
        else f"[Implementación {lang_upper}] Completa el esqueleto en {lang_upper} aplicando {title} y cuidando los casos borde."
    )

    return [
        {
            "id": "q1",
            "question": q_concept,
            "rubric_points": [p[:160] for p in key_phrases[:2]],
            "challenge_type": "concept",
            "language": lang,
            "starter_code": None,
        },
        {
            "id": "q2",
            "question": (
                f"[Debugging {lang_upper}] Revisa el siguiente código asociado a {title}, identifica el bug "
                "y edítalo directamente en el editor para corregirlo."
            ),
            "rubric_points": [
                f"Identifica y corrige el bug técnico en {title}",
                key_phrases[0][:160],
            ],
            "challenge_type": "debug",
            "language": lang,
            "starter_code": _fallback_starter_code(
                language=lang,
                challenge_type="debug",
                node_title=title,
                index=node_index,
            ),
        },
        {
            "id": "q3",
            "question": second_question,
            "rubric_points": [
                f"Explica o implementa con precisión el comportamiento de {title}",
                key_phrases[min(1, len(key_phrases) - 1)][:160],
            ],
            "challenge_type": second_type,
            "language": lang,
            "starter_code": _fallback_starter_code(
                language=lang,
                challenge_type=second_type,
                node_title=title,
                index=node_index,
            ),
        },
    ]


def _build_fallback_language_studio_prompts(
    *,
    branch: str,
    title: str,
    course_title: str,
    key_phrases: list[str],
    node_index: int = 1,
) -> list[dict[str, Any]]:
    """Construye los eval_prompts deterministas de un nodo language_studio mezclando las 4 mecánicas interactivas."""
    p1_criterion = key_phrases[0][:160]
    p2_criterion = key_phrases[min(1, len(key_phrases) - 1)][:160]
    idx0 = max(0, node_index - 1)

    word_order_prompt = {
        "id": "q_wo",
        "question": (
            f"[{title}] Ordena los bloques para formar una oración natural en inglés "
            "y descarta los distractores de interferencia español-inglés."
        ),
        "rubric_points": [
            f"Construye la oración en orden natural en inglés aplicando {title}",
            "Descarta distractores típicos de interferencia español-inglés",
        ],
        "challenge_type": "word_order",
        "language": "en",
        "starter_code": None,
        "interaction_data": normalize_language_interaction_data(
            "word_order", None, node_title=title, idx=idx0
        ),
    }
    categorize_prompt = {
        "id": "q_cat",
        "question": (
            f"[{title}] Clasifica cada bloque en la categoría gramatical o situacional correcta "
            "sin dejar elementos sin asignar."
        ),
        "rubric_points": [
            f"Distingue correctamente las categorías funcionales de {title}",
            p1_criterion,
        ],
        "challenge_type": "categorize",
        "language": "en",
        "starter_code": None,
        "interaction_data": normalize_language_interaction_data(
            "categorize", None, node_title=title, idx=idx0
        ),
    }
    find_error_prompt = {
        "id": "q_fe",
        "question": (
            f"[{title}] Inspecciona la oración en inglés: señala el error típico de hispanohablante "
            "y escribe su corrección natural (o indica 'Sin error' si es válida)."
        ),
        "rubric_points": [
            f"Detecta y corrige el error de interferencia L1-español vinculado a {title}",
            p2_criterion,
        ],
        "challenge_type": "find_error",
        "language": "en",
        "starter_code": None,
        "interaction_data": normalize_language_interaction_data(
            "find_error", None, node_title=title, idx=idx0
        ),
    }
    dictation_prompt = {
        "id": "q_di",
        "question": (
            f"[{title}] Escucha el audio en inglés y transcribe exactamente la oración completa "
            "cuidando auxiliares, plurales y ortografía."
        ),
        "rubric_points": [
            f"Transcribe con precisión la frase dictada aplicando {title}",
            "Respeta auxiliares, conjugación y ortografía natural en inglés",
        ],
        "challenge_type": "dictation",
        "language": "en",
        "starter_code": None,
        "interaction_data": normalize_language_interaction_data(
            "dictation", None, node_title=title, idx=idx0
        ),
    }

    if branch == "practice":
        practice_mix = [
            find_error_prompt,
            word_order_prompt,
            categorize_prompt,
            dictation_prompt,
            {
                "id": "q5",
                "question": (
                    f"[Writing / Translation · {title}] Write in natural English (1-2 complete sentences): "
                    "'Ella estudia inglés todos los días en la universidad, pero no tiene clases los sábados.'"
                ),
                "rubric_points": [
                    "Respeta el orden Sujeto + Verbo + Complemento y la conjugación de tercera persona singular",
                    p2_criterion,
                ],
                "challenge_type": "translate",
                "language": "en",
                "starter_code": None,
                "interaction_data": None,
            },
            {
                "id": "q6",
                "question": (
                    f"What is your daily routine at university and what are your main study habits for {course_title}? "
                    "Answer in 3-4 complete sentences in English."
                ),
                "rubric_points": [
                    "Responde en 3-4 oraciones completas y comprensibles en inglés",
                    f"Utiliza vocabulario y estructuras de {title} con concordancia gramatical",
                ],
                "challenge_type": "speaking_prompt",
                "language": "en",
                "starter_code": None,
                "interaction_data": None,
            },
        ]
        for q_idx, item in enumerate(practice_mix, start=1):
            item["id"] = f"q{q_idx}"
        return practice_mix

    fill_variants = [
        "Complete with there is / there are / some / any: ___ ___ ___ coffee on the table, or do we need to buy more?",
        "Complete with Present Simple (do / does / verb + -s): What time ___ she usually ___ her classes on Mondays?",
    ]
    translate_variants = [
        "Translate or write in natural English (1-2 sentences): 'Hay algunos libros sobre el escritorio, pero no hay ningún cuaderno.'",
        "Translate or write in natural English (1-2 sentences): 'Mi compañero estudia en la biblioteca cada mañana y repasa vocabulario.'",
    ]
    speaking_variants = [
        "What is your daily routine on weekdays and what are your study habits? Answer in 3-4 sentences in English.",
        "Describe your classroom or workspace at home and mention three things you use to study. Answer in 3-4 sentences in English.",
    ]
    v_idx = idx0 % 2

    fill_prompt = {
        "id": "q1",
        "question": f"[{title}] {fill_variants[v_idx]}",
        "rubric_points": [
            f"Aplica la estructura gramatical correcta de {title}",
            p1_criterion,
        ],
        "challenge_type": "fill_blank",
        "language": "en",
        "starter_code": None,
        "interaction_data": None,
    }
    translate_prompt = {
        "id": "q2",
        "question": f"[{title}] {translate_variants[v_idx]}",
        "rubric_points": [
            "Construye oraciones naturales en inglés sin omitir el sujeto ni confundir auxiliares",
            p2_criterion,
        ],
        "challenge_type": "translate",
        "language": "en",
        "starter_code": None,
        "interaction_data": None,
    }
    speaking_prompt = {
        "id": "q3",
        "question": speaking_variants[v_idx],
        "rubric_points": [
            "Comunica ideas claras en 3-4 oraciones completas en inglés",
            f"Integra vocabulario y gramática pertinente de {title}",
        ],
        "challenge_type": "speaking_prompt",
        "language": "en",
        "starter_code": None,
        "interaction_data": None,
    }

    if node_index == 1:
        selected = [fill_prompt, translate_prompt, speaking_prompt, word_order_prompt]
    elif idx0 % 4 == 1:
        selected = [categorize_prompt, find_error_prompt, translate_prompt, speaking_prompt]
    elif idx0 % 4 == 2:
        selected = [dictation_prompt, word_order_prompt, fill_prompt]
    elif idx0 % 4 == 3:
        selected = [find_error_prompt, categorize_prompt, dictation_prompt]
    else:
        selected = [word_order_prompt, dictation_prompt, translate_prompt, speaking_prompt]

    for q_idx, item in enumerate(selected, start=1):
        item["id"] = f"q{q_idx}"
    return selected


def _build_fallback_math_lab_prompts(
    *,
    branch: str,
    title: str,
    course_title: str,
    key_phrases: list[str],
    node_index: int = 1,
) -> list[dict[str, Any]]:
    """Construye eval_prompts deterministas para `math_lab` (numeric_solve, step_derivation, math_error, concept)."""
    p1 = key_phrases[0][:160]
    p2 = key_phrases[min(1, len(key_phrases) - 1)][:160]
    idx0 = max(0, node_index - 1)

    numeric_prompt: dict[str, Any] = {
        "id": "q1",
        "question": (
            f"Calcula numéricamente el valor esperado para un caso aplicado de **{title}** en {course_title} "
            f"(ej. tasa efectiva / razón de cambio con entrada base $x_0 = 100$ y factor $1.25$) mostrando tus pasos."
        ),
        "rubric_points": [
            f"Plantea la ecuación correcta de {title} con sus variables y unidades",
            "Obtiene el valor numérico final correcto ($125$) dentro de la tolerancia",
        ],
        "challenge_type": "numeric_solve",
        "language": "text",
        "starter_code": None,
        "interaction_data": {
            "expected_value": 125.0,
            "tolerance_rel": 0.02,
            "tolerance_abs": 1e-4,
            "requires_steps": True,
        },
    }
    derivation_prompt: dict[str, Any] = {
        "id": "q2",
        "question": (
            f"Plantea y deriva paso a paso la expresión formal de **{title}** ({course_title}), "
            "indicando el significado de cada variable y los supuestos del modelo."
        ),
        "rubric_points": [
            p1,
            f"Justifica cada transformación algebraica o paso lógico en {title}",
        ],
        "challenge_type": "step_derivation",
        "language": "text",
        "starter_code": None,
        "interaction_data": {
            "variables": ["x", "y"],
        },
    }
    error_prompt: dict[str, Any] = {
        "id": "q3",
        "question": (
            f"Revisa la siguiente resolución paso a paso sobre **{title}**: haz clic en el paso que contiene "
            "el error matemático y escribe la corrección."
        ),
        "rubric_points": [
            "Identifica exactamente el paso donde se rompe la equivalencia matemática",
            "Propone la expresión corregida con signos y operaciones válidas",
        ],
        "challenge_type": "math_error",
        "language": "text",
        "starter_code": None,
        "interaction_data": {
            "steps": [
                f"Paso 1: Se plantea la relación base de {title}: $y = \\frac{{a}}{{1 + r}}$ con $a = 120$ y $r = 0.20$.",
                "Paso 2: Al despejar el denominador se multiplica en vez de dividir: $y = 120 \\times 1.20$.",
                "Paso 3: Se concluye $y = 144$.",
            ],
            "error_step_index": 1,
            "correction_latex": "y = \\frac{120}{1.20} = 100",
            "allow_no_error": True,
        },
    }
    concept_prompt: dict[str, Any] = {
        "id": "q4",
        "question": (
            f"Discriminación de modelos ({title}): ¿en qué condiciones se aplica este enfoque en {course_title} "
            "y cuándo fallaría o requeriría otro modelo?"
        ),
        "rubric_points": [
            p2,
            f"Distingue supuestos de validez e interpretación de resultados en {title}",
        ],
        "challenge_type": "concept",
        "language": "text",
        "starter_code": None,
        "interaction_data": None,
    }

    if branch == "practice":
        extra_numeric: dict[str, Any] = {
            "id": "q5",
            "question": (
                f"Caso integrador ({title}): si una magnitud crece de $80$ a $100$, calcula la variación porcentual "
                "relativa expresada como proporción o porcentaje (ej. `25%` o `0.25`)."
            ),
            "rubric_points": [
                "Aplica correctamente la variación relativa $\\frac{V_f - V_i}{V_i}$",
                "Entrega el valor numérico exacto ($0.25$ o $25\\%$)",
            ],
            "challenge_type": "numeric_solve",
            "language": "text",
            "starter_code": None,
            "interaction_data": {
                "expected_value": 0.25,
                "tolerance_rel": 0.02,
                "tolerance_abs": 1e-4,
                "requires_steps": True,
            },
        }
        extra_deriv: dict[str, Any] = {
            "id": "q6",
            "question": (
                f"Síntesis de examen ({title}): construye la deducción general conectando los supuestos previos "
                f"de {course_title} y explica cómo verificar la coherencia dimensional o de signo del resultado."
            ),
            "rubric_points": [
                p1,
                "Verifica signos, dominio o consistencia dimensional del resultado final",
            ],
            "challenge_type": "step_derivation",
            "language": "text",
            "starter_code": None,
            "interaction_data": {
                "variables": ["x", "r", "t"],
            },
        }
        selected = [
            numeric_prompt,
            error_prompt,
            derivation_prompt,
            concept_prompt,
            extra_numeric,
            extra_deriv,
        ]
    elif idx0 % 3 == 0:
        selected = [numeric_prompt, derivation_prompt, concept_prompt]
    elif idx0 % 3 == 1:
        selected = [derivation_prompt, error_prompt, concept_prompt]
    else:
        selected = [numeric_prompt, error_prompt, derivation_prompt]

    for q_idx, item in enumerate(selected, start=1):
        item["id"] = f"q{q_idx}"
    return selected


def _normalize_prompt_item(
    raw_prompt: dict[str, Any],
    *,
    p_idx: int,
    node_title: str,
    nid: str,
    engine_type: str,
    default_language: str,
) -> dict[str, Any]:
    """Normaliza un item de eval_prompts preservando challenge_type, language, starter_code e interaction_data."""
    pts = [str(x).strip() for x in (raw_prompt.get("rubric_points") or []) if str(x).strip()]
    if not pts:
        pts = [f"Explica los conceptos centrales de {node_title}"]

    raw_ct = str(raw_prompt.get("challenge_type") or "concept").strip().lower()
    challenge_type = raw_ct if raw_ct in ALL_VALID_CHALLENGE_TYPES else "concept"

    raw_lang = str(raw_prompt.get("language") or "").strip().lower()
    if raw_lang in ("cpp", "c++"):
        raw_lang = "c"
    elif raw_lang in ("rlang", "r-lang", "rstudio"):
        raw_lang = "r"
    elif raw_lang in ("english", "eng", "en-us", "en-gb", "en-au"):
        raw_lang = "en"
    if engine_type == "language_studio" or challenge_type in LANGUAGE_CHALLENGE_TYPES:
        language = "en"
    elif challenge_type in MATH_CHALLENGE_TYPES:
        language = "text"
    elif raw_lang in _ALL_PROMPT_LANGUAGES:
        language = raw_lang
    else:
        language = (
            default_language
            if (
                engine_type == "code_lab"
                or (
                    engine_type == "math_lab"
                    and challenge_type in ("trace", "debug", "implement")
                    and default_language in _CODE_LANGUAGES
                )
            )
            else "text"
        )

    starter_raw = raw_prompt.get("starter_code")
    if (
        isinstance(starter_raw, str)
        and challenge_type not in LANGUAGE_CHALLENGE_TYPES
        and challenge_type not in MATH_CHALLENGE_TYPES
    ):
        starter_code: str | None = starter_raw.strip()
    else:
        starter_code = None

    if challenge_type in ("trace", "debug") and not starter_code:
        starter_code = _fallback_starter_code(
            language=language if language not in ("text", "en") else default_language,
            challenge_type=challenge_type,
            node_title=node_title,
            index=p_idx,
        )
        if language in ("text", "en"):
            language = default_language if default_language not in ("text", "en") else "java"
    elif challenge_type == "implement":
        if starter_code is None:
            starter_code = _fallback_starter_code(
                language=language if language not in ("text", "en") else default_language,
                challenge_type="implement",
                node_title=node_title,
                index=p_idx,
            )
        if language in ("text", "en"):
            language = default_language if default_language not in ("text", "en") else "java"

    raw_question = str(raw_prompt.get("question") or f"Explica con tus palabras {node_title or nid}.")
    clean_question, clean_starter = sanitize_code_prompt(raw_question, starter_code, language)
    interaction_data = normalize_language_interaction_data(
        challenge_type,
        raw_prompt.get("interaction_data"),
        question=clean_question,
        node_title=node_title,
        idx=max(0, p_idx - 1),
    )
    if (
        challenge_type == "step_derivation"
        and isinstance(interaction_data, dict)
        and looks_like_code_in_step_derivation(str(interaction_data.get("expected_latex") or ""))
    ):
        challenge_type = "concept"
        interaction_data = None
    if challenge_type == "dictation" and isinstance(interaction_data, dict):
        clean_question = sanitize_dictation_question(
            clean_question, str(interaction_data.get("audio_text") or "")
        )

    return {
        "id": str(raw_prompt.get("id") or f"q{p_idx}"),
        "question": clean_question,
        "rubric_points": pts,
        "challenge_type": challenge_type,
        "language": language,
        "starter_code": clean_starter,
        "interaction_data": interaction_data,
    }


_normalize_eval_prompt = _normalize_prompt_item


def _is_valid_title(raw: str) -> bool:
    cleaned = re.sub(r"^[-=*_#:\s.]+|[-=*_#:\s.]+$", "", raw.strip())
    if not cleaned:
        return False
    return sum(1 for c in cleaned if c.isalnum()) >= 3


def _sanitize_title(raw: str, fallback: str) -> str:
    cleaned = re.sub(r"^[-=*_#:\s.]+|[-=*_#:\s.]+$", "", raw.strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if sum(1 for c in cleaned if c.isalnum()) < 3:
        return fallback
    return cleaned


def _clean_text(raw: str) -> str:
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = _SEPARATOR_LINE_RE.sub("", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _split_oversized_block(text: str, max_chunk_chars: int = 3200) -> list[str]:
    """Divide sin perdida un bloque largo (> max_chunk_chars) por parrafos, lineas o palabras."""
    cleaned = text.strip()
    if len(cleaned) <= max_chunk_chars:
        return [cleaned] if cleaned else []

    def _break_unit(unit: str) -> list[str]:
        if len(unit) <= max_chunk_chars:
            return [unit]
        lines = [ln.strip() for ln in unit.splitlines() if ln.strip()]
        if len(lines) > 1:
            grouped: list[str] = []
            cur_lines: list[str] = []
            cur_len = 0
            for ln in lines:
                if len(ln) > max_chunk_chars:
                    if cur_lines:
                        grouped.append("\n".join(cur_lines))
                        cur_lines = []
                        cur_len = 0
                    grouped.extend(_break_unit(ln))
                elif cur_lines and cur_len + 1 + len(ln) > max_chunk_chars:
                    grouped.append("\n".join(cur_lines))
                    cur_lines = [ln]
                    cur_len = len(ln)
                else:
                    cur_len = cur_len + (1 if cur_lines else 0) + len(ln)
                    cur_lines.append(ln)
            if cur_lines:
                grouped.append("\n".join(cur_lines))
            return grouped

        pieces: list[str] = []
        remaining = unit
        while len(remaining) > max_chunk_chars:
            cut = remaining.rfind(" ", 0, max_chunk_chars)
            if cut < max_chunk_chars // 2:
                cut = max_chunk_chars
            head = remaining[:cut].strip()
            if head:
                pieces.append(head)
            remaining = remaining[cut:].strip()
        if remaining:
            pieces.append(remaining)
        return pieces

    paragraphs = [p.strip() for p in re.split(r"\n{2,}", cleaned) if p.strip()]
    atomic_units: list[str] = []
    for para in paragraphs:
        atomic_units.extend(_break_unit(para))

    chunks_out: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for unit in atomic_units:
        added_len = len(unit) + (2 if buf else 0)
        if buf and buf_len + added_len > max_chunk_chars:
            chunks_out.append("\n\n".join(buf))
            buf = [unit]
            buf_len = len(unit)
        else:
            buf.append(unit)
            buf_len += added_len
    if buf:
        chunks_out.append("\n\n".join(buf))
    return chunks_out


def extract_chunks_from_bytes(filename: str, data: bytes) -> list[ExtractedChunk]:
    """Extrae secciones de texto desde .pdf, .pptx, .docx, .md o .txt."""
    safe_name = Path(filename).name
    ext = Path(safe_name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Formato no soportado '{ext}'. Usa PDF, PPTX, DOCX, MD o TXT.")

    chunks: list[ExtractedChunk] = []

    if ext == ".pdf":
        from pypdf import PdfReader  # type: ignore[import-untyped]

        reader = PdfReader(io.BytesIO(data))
        for idx, page in enumerate(reader.pages, start=1):
            txt = _clean_text(page.extract_text() or "")
            if txt:
                chunks.append(
                    ExtractedChunk(
                        source_file=safe_name,
                        section_title=f"Pagina {idx}",
                        content=txt[:4000],
                    )
                )

    elif ext == ".pptx":
        from pptx import Presentation  # type: ignore[import-untyped]

        prs = Presentation(io.BytesIO(data))
        for idx, slide in enumerate(prs.slides, start=1):
            lines: list[str] = []
            title_text = ""
            if slide.shapes.title and slide.shapes.title.text:
                title_text = slide.shapes.title.text.strip()
            for shape in slide.shapes:
                if getattr(shape, "has_text_frame", False):
                    t = shape.text_frame.text.strip()
                    if t:
                        lines.append(t)
            txt = _clean_text("\n".join(lines))
            if txt and sum(1 for c in txt if c.isalnum()) >= 3:
                clean_slide_title = _sanitize_title(_truncate_clean(title_text, 60), "")
                sec = f"Slide {idx}: {clean_slide_title}" if clean_slide_title else f"Slide {idx}"
                chunks.append(
                    ExtractedChunk(
                        source_file=safe_name,
                        section_title=sec,
                        content=txt[:4000],
                    )
                )

    elif ext == ".docx":
        from docx import Document  # type: ignore[import-untyped]

        doc = Document(io.BytesIO(data))
        current_title = "Seccion 1"
        current_lines: list[str] = []
        sec_idx = 1
        for para in doc.paragraphs:
            t = para.text.strip()
            if not t or _SEPARATOR_LINE_RE.match(t):
                continue
            style_name = (para.style.name if para.style else "").lower()
            if "heading" in style_name or "titulo" in style_name:
                if current_lines:
                    body_txt = _clean_text("\n".join(current_lines))[:4000]
                    if sum(1 for c in body_txt if c.isalnum()) >= 3:
                        chunks.append(
                            ExtractedChunk(
                                source_file=safe_name,
                                section_title=current_title,
                                content=body_txt,
                            )
                        )
                    current_lines = []
                sec_idx += 1
                current_title = _sanitize_title(_truncate_clean(t, 80), f"Seccion {sec_idx}")
            else:
                current_lines.append(t)
                if sum(len(x) for x in current_lines) >= 2500:
                    body_txt = _clean_text("\n".join(current_lines))[:4000]
                    if sum(1 for c in body_txt if c.isalnum()) >= 3:
                        chunks.append(
                            ExtractedChunk(
                                source_file=safe_name,
                                section_title=current_title,
                                content=body_txt,
                            )
                        )
                    current_lines = []
                    sec_idx += 1
                    current_title = f"Seccion {sec_idx}"
        if current_lines:
            body_txt = _clean_text("\n".join(current_lines))[:4000]
            if sum(1 for c in body_txt if c.isalnum()) >= 3:
                chunks.append(
                    ExtractedChunk(
                        source_file=safe_name,
                        section_title=current_title,
                        content=body_txt,
                    )
                )

    else:
        # .md o .txt
        raw_text = data.decode("utf-8", errors="replace")
        raw_text = _SEPARATOR_LINE_RE.sub("", raw_text)
        parts = re.split(r"(?m)^(?=#{1,3}\s+)", raw_text)
        parts = [p.strip() for p in parts if p.strip()]
        has_headings = len(parts) > 1 or (
            len(parts) == 1 and bool(re.match(r"^#{1,3}\s+", parts[0]))
        )
        if not has_headings:
            # Dividir por bloques de parrafos sin truncado silencioso
            paras = [p.strip() for p in re.split(r"\n{2,}", raw_text) if p.strip() and _is_valid_title(p)]
            buf: list[str] = []
            sec_idx = 1

            def _flush_plain_buf(raw_buf: list[str]) -> None:
                nonlocal sec_idx
                body_txt = _clean_text("\n\n".join(raw_buf))
                if sum(1 for c in body_txt if c.isalnum()) < 3:
                    return
                for sub_body in _split_oversized_block(body_txt, max_chunk_chars=3200):
                    if sum(1 for c in sub_body if c.isalnum()) >= 3:
                        chunks.append(
                            ExtractedChunk(
                                source_file=safe_name,
                                section_title=f"Seccion {sec_idx}",
                                content=sub_body,
                            )
                        )
                        sec_idx += 1

            for p in paras:
                buf.append(p)
                if sum(len(x) for x in buf) >= 1200:
                    _flush_plain_buf(buf)
                    buf = []
            if buf:
                _flush_plain_buf(buf)
        else:
            for idx, part in enumerate(parts, start=1):
                first_line, _, rest = part.partition("\n")
                raw_heading = _truncate_clean(re.sub(r"^#{1,3}\s*", "", first_line).strip(), 80)
                body = _clean_text(rest if rest.strip() else first_line)
                if sum(1 for c in body if c.isalnum()) < 3:
                    continue
                if not _is_valid_title(raw_heading):
                    first_body_line = next((ln.strip() for ln in body.splitlines() if _is_valid_title(ln)), "")
                    heading = _sanitize_title(_truncate_clean(first_body_line, 65), f"Seccion {idx}")
                else:
                    heading = _sanitize_title(raw_heading, f"Seccion {idx}")
                if len(body) <= 3200:
                    chunks.append(
                        ExtractedChunk(
                            source_file=safe_name,
                            section_title=heading,
                            content=body,
                        )
                    )
                else:
                    sub_bodies = _split_oversized_block(body, max_chunk_chars=3200)
                    for sub_idx, sub_body in enumerate(sub_bodies, start=1):
                        if sum(1 for c in sub_body if c.isalnum()) < 3:
                            continue
                        sub_title = heading if len(sub_bodies) == 1 else f"{heading} (parte {sub_idx})"
                        chunks.append(
                            ExtractedChunk(
                                source_file=safe_name,
                                section_title=sub_title,
                                content=sub_body,
                            )
                        )

    if not chunks:
        raise ValueError(f"El archivo '{safe_name}' no contiene texto extraible.")
    return chunks


def index_chunks_in_fts(
    conn: DbConnection,
    course_id: str,
    chunks: list[ExtractedChunk],
    *,
    user_id: str = "local",
) -> int:
    """Reemplaza e indexa los chunks del ramo en ChunkSearchStore (FTS5 en SQLite / tsvector en Postgres)."""
    _, keys = _resolve_fts_course_keys(conn, course_id, user_id=user_id)
    count = ChunkSearchStore(conn).replace_chunks(
        user_id=user_id,
        course_id=course_id,
        course_keys=keys,
        chunks=chunks,
    )
    conn.commit()
    return count


def append_chunks_in_fts(
    conn: DbConnection,
    course_id: str,
    chunks: list[ExtractedChunk],
    *,
    user_id: str = "local",
) -> int:
    """Agrega chunks nuevos en ChunkSearchStore conservando archivos previos (reemplaza solo si coincide filename)."""
    _, keys = _resolve_fts_course_keys(conn, course_id, user_id=user_id)
    total = ChunkSearchStore(conn).append_chunks(
        user_id=user_id,
        course_id=course_id,
        course_keys=keys,
        chunks=chunks,
    )
    conn.commit()
    return total


def _strip_bullet_lists(story: str) -> str:
    """Convierte cualquier linea con viñetas en prosa fluida preservando bloques de codigo y bloques $$...$$ / \\[...\\]."""
    normalized = normalize_latex_delimiters(story or "")
    lines = normalized.splitlines()
    cleaned_lines: list[str] = []
    in_code_block = False
    in_math_block = False
    for ln in lines:
        stripped = ln.strip()
        if stripped.startswith("```"):
            in_code_block = not in_code_block
            cleaned_lines.append(stripped)
            continue
        if in_code_block:
            cleaned_lines.append(ln.rstrip())
            continue
        if (stripped.startswith("$$") and stripped.endswith("$$") and len(stripped) > 2) or (
            stripped.startswith(r"\[") and stripped.endswith(r"\]") and len(stripped) > 4
        ):
            cleaned_lines.append(ln.rstrip())
            continue
        if (
            stripped == "$$"
            or (not in_math_block and stripped.startswith(("$$", r"\[")))
            or (in_math_block and stripped.endswith(("$$", r"\]")))
        ):
            in_math_block = not in_math_block
            cleaned_lines.append(ln.rstrip())
            continue
        if in_math_block:
            cleaned_lines.append(ln.rstrip())
            continue
        if not stripped:
            cleaned_lines.append("")
            continue
        # Preservar tablas Markdown intactas
        if "|" in stripped and (
            stripped.startswith("|") or stripped.count("|") >= 2 or re.match(r"^\s*:?-{2,}:?\s*\|", stripped)
        ):
            cleaned_lines.append(stripped)
            continue
        s = re.sub(r"^[-*•]\s+", "", stripped)
        s = re.sub(r"^\d+[.)]\s+", "", s)
        cleaned_lines.append(s)
    prose = "\n".join(cleaned_lines)
    prose = re.sub(r"\n{3,}", "\n\n", prose).strip()
    return prose


_GENERIC_SUBHEADING_RE = re.compile(
    r"^(?:"
    r"core\s+structures?"
    r"|common\s+spanish[\s-]*speaker\s+traps?"
    r"|essential\s+uses?"
    r"|key\s+vocabulary"
    r"|grammar\s+(?:notes?|focus|rules?)"
    r"|common\s+(?:mistakes?|errors?|traps?)"
    r"|examples?"
    r"|summary"
    r"|practice"
    r"|exercises?"
    r"|ejemplos?"
    r"|resumen"
    r"|pr[aá]ctica"
    r"|ejercicios?"
    r")$",
    re.IGNORECASE,
)


def _is_generic_subheading(title: str) -> bool:
    cleaned = re.sub(r"^(?:Seccion|Pagina|Slide)\s+\d+[:\s]*", "", (title or "").strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*\(parte\s+\d+\)\s*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^[\d.)\-\s]+", "", cleaned).strip()
    return bool(cleaned and _GENERIC_SUBHEADING_RE.match(cleaned))


def _group_chunks_avoiding_generic_titles(chunks: list[ExtractedChunk]) -> list[tuple[str, str]]:
    """Agrupa encabezados genericos (ej. Core Structures / Essential Uses) bajo su encabezado padre para evitar duplicados."""
    grouped: list[tuple[str, str]] = []
    title_index: dict[str, int] = {}

    for ch in chunks:
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", ch.content) if len(s.strip()) > 25]
        if not sentences:
            sentences = [ch.content[:300]]
        snippet = " ".join(sentences[:6]).strip()

        raw_sec = re.sub(r"^(?:Seccion|Pagina|Slide)\s+\d+[:\s]*", "", ch.section_title).strip()
        if _is_generic_subheading(raw_sec):
            if grouped:
                prev_title, prev_text = grouped[-1]
                merged_text = f"{prev_text} {snippet}".strip()[:1600]
                grouped[-1] = (prev_title, merged_text)
                continue
            stem = _sanitize_title(Path(ch.source_file).stem.replace("_", " ").replace("-", " "), "Unidad")
            qualified = f"{stem} · {raw_sec}"
            norm_key = qualified.lower()
            if norm_key in title_index:
                idx = title_index[norm_key]
                pt, px = grouped[idx]
                grouped[idx] = (pt, f"{px} {snippet}".strip()[:1600])
            else:
                title_index[norm_key] = len(grouped)
                grouped.append((qualified, snippet))
            continue

        norm_key = raw_sec.lower()
        if norm_key and norm_key in title_index:
            idx = title_index[norm_key]
            pt, px = grouped[idx]
            grouped[idx] = (pt, f"{px} {snippet}".strip()[:1600])
        else:
            if norm_key:
                title_index[norm_key] = len(grouped)
            grouped.append((ch.section_title, snippet))

    return grouped


def _build_fallback_concept_practice_prompts(
    *,
    title: str,
    course_title: str,
    world_metaphor: str,
    question_style: str,
    key_phrases: list[str],
) -> list[dict[str, Any]]:
    """Genera 6 ejercicios integradores para nodos practice en concept_tree (offline)."""
    p1 = key_phrases[0][:160]
    p2 = key_phrases[min(1, len(key_phrases) - 1)][:160]
    q_base = _build_fallback_question(
        question_style=question_style,
        title=title,
        course_title=course_title,
        world_metaphor=world_metaphor,
    )
    specs = [
        (q_base, [p1, p2]),
        (
            f"[Caso Integrador 2 · {title}] Ante un fallo en {world_metaphor}, ¿qué condición técnica verificarías primero y por qué?",
            [f"Identifica la causa raíz vinculada a {title}", p1],
        ),
        (
            f"[Contraste · {title}] Compara dos decisiones posibles en {course_title} y justifica cuál preserva mejor los invariantes del sistema.",
            [f"Compara ventajas y riesgos técnicos en {title}", p2],
        ),
        (
            f"[Diagnóstico · {title}] Si una regla clave de {title} deja de cumplirse en operación real, ¿qué consecuencia directa observarías?",
            [f"Relaciona causa y efecto ante una falla en {title}", p1],
        ),
        (
            f"[Aplicación · {title}] Diseña un ejemplo concreto en {course_title} donde aplicar {title} evite un error frecuente.",
            [f"Propone un caso aplicado coherente sobre {title}", p2],
        ),
        (
            f"[Síntesis de Examen · {title}] Resume en 3 pasos cómo validarías una solución completa de {title} sin consultar apuntes.",
            [f"Estructura criterios verificables de validación para {title}", p1],
        ),
    ]
    return [
        {
            "id": f"q{idx}",
            "question": question,
            "rubric_points": pts,
            "challenge_type": "concept",
            "language": "text",
            "starter_code": None,
        }
        for idx, (question, pts) in enumerate(specs, start=1)
    ]


def _build_fallback_story(
    *,
    explanation_style: str,
    title: str,
    course_title: str,
    world_metaphor: str,
    text_snippet: str,
    key_phrases: list[str],
    engine_type: str = "concept_tree",
    default_language: str = "text",
    branch: str = "theory",
) -> str:
    if branch == "practice":
        return _strip_bullet_lists(
            f"Objetivo del taller **{title}**: aplicar a ciegas los conceptos previos de {course_title} en una batería "
            f"de retos prácticos variados.\n"
            f"Escenario operativo: resolverás casos integradores combinando **{key_phrases[0][:90]}** y "
            f"**{key_phrases[min(1, len(key_phrases) - 1)][:90]}** sin consultar tus apuntes.\n"
            f"Meta de aprobación: alcanzar al menos 7/10 demostrando dominio autónomo antes del examen."
        )
    if engine_type == "language_studio":
        return _strip_bullet_lists(
            f"En **{title}** dentro de {course_title}, trabajamos estructuras esenciales en inglés a partir de tus "
            f"apuntes: {text_snippet[:420]}. Para construir oraciones **afirmativas**, respeta siempre el **orden "
            f"Sujeto + Verbo + Complemento** sin omitir nunca el pronombre sujeto; en **negativas e interrogativas**, "
            f"apóyate en el **auxiliar correspondiente** (`do/does` o `verb to be`) cuidando que {key_phrases[0]} y "
            f"además {key_phrases[1]}.\n\n"
            f"{_fallback_language_story_examples(title)}\n\n"
            f"Una **trampa típica de hispanohablantes** es traducir literalmente desde el español omitiendo `\"It\"` "
            f"o agregando `-s` después de `doesn't` (di `\"She doesn't study at night\"` — ella no estudia de noche — "
            f"y nunca `\"She doesn't studies\"`). Al responder en el examen de {course_title}, verifica primero quién "
            f"es el sujeto y si el sustantivo es contable o incontable."
        )
    if engine_type == "math_lab":
        return _strip_bullet_lists(
            f"En **{title}** dentro de {course_title}, modelamos cuantitativamente las relaciones clave extraídas "
            f"de tus apuntes: {text_snippet[:440]}. Antes de sustituir valores, identifica con claridad las "
            f"**variables de entrada**, sus **unidades** y las **condiciones de validez**: {key_phrases[0]}.\n\n"
            "$$\n"
            "\\text{Modelo} :\\; y = f(x_1, x_2, \\dots, x_n)\n"
            "$$\n\n"
            f"Ejemplo resuelto paso a paso: al aplicar **{title}** en {course_title}, plantea primero la "
            f"ecuación simbólica completa, sustituye los datos verificando que {key_phrases[1]} y comprueba el "
            f"**signo**, la **escala** y las **unidades** del resultado final antes de redondear."
        )
    code_section = (
        f"\n\n{_fallback_story_code_block(title, default_language)}\n\n"
        if engine_type == "code_lab" and _text_contains_code_signals(text_snippet, default_language)
        else "\n\n"
    )
    if explanation_style == "direct":
        return _strip_bullet_lists(
            f"**{title}** en {course_title} aborda directamente los **fundamentos técnicos** extraídos de tus apuntes: "
            f"{text_snippet[:480]}.\n\n"
            f"El **mecanismo principal** establece que {key_phrases[0]}. Además, para garantizar una operación "
            f"correcta del sistema se requiere que {key_phrases[1]}."
            f"{code_section}"
            f"Al evaluar **{title}** en {course_title}, verifica qué **invariante** protege este componente y qué "
            f"consecuencia técnica ocurre si esa condición deja de cumplirse."
        )
    if explanation_style == "structured":
        return _strip_bullet_lists(
            f"Concepto central: **{title}** dentro de {course_title} estructura los **principios técnicos** descritos en tus apuntes: "
            f"{text_snippet[:480]}.\n\n"
            f"Causa y efecto: La **relación causal** principal determina que {key_phrases[0]}. Como consecuencia directa, "
            f"{key_phrases[1]} cuando el sistema opera bajo **condiciones reales**."
            f"{code_section}"
            f"Ejemplo concreto: En una aplicación práctica o evaluación de {course_title}, comprobar las propiedades "
            f"de **{title}** permite diagnosticar fallos y justificar la solución técnica paso a paso."
        )
    return _strip_bullet_lists(
        f"Situémonos en {world_metaphor} para entender por qué **{title}** es una pieza fundamental dentro de "
        f"{course_title}. Cuando observamos el sistema en **operación real**, lo primero que salta a la vista es cómo "
        f"se encadenan las decisiones técnicas a partir de tus apuntes: {text_snippet[:480]}.\n\n"
        f"Si lo llevas a un escenario concreto dentro de {world_metaphor}, no basta con repetir definiciones "
        f"de memoria. Lo decisivo es seguir la relación de **causa y efecto** paso a paso: {key_phrases[0]}. "
        f"Además, ten siempre presente que {key_phrases[1]}, porque esa conexión explica cómo interactúan "
        f"los componentes cuando la carga o la complejidad aumentan."
        f"{code_section}"
        f"Por eso, al enfrentarte a un caso práctico o examen de {course_title} dentro de {world_metaphor}, "
        f"pregúntate primero qué **invariante** protege **{title}** y qué ocurriría si esa pieza fallara; así podrás "
        f"diagnosticar y justificar tu solución con criterio propio."
    )


def _build_fallback_question(
    *,
    question_style: str,
    title: str,
    course_title: str,
    world_metaphor: str,
) -> str:
    if question_style == "scenario":
        return (
            f"En un caso aplicado dentro de {world_metaphor}, ¿como funciona {title} y como diagnosticarias "
            f"un problema real en {course_title}?"
        )
    return f"Explica con precision tecnica como funciona {title} y que problema concreto resuelve en {course_title}."


def _fallback_nodes_from_chunks(
    *,
    course_title: str,
    world_metaphor: str,
    chunks: list[ExtractedChunk],
    explanation_style: str = "narrative",
    question_style: str = "direct",
    engine_type: str = "concept_tree",
    default_language: str = "text",
) -> list[dict[str, Any]]:
    """Construye de 6 a 8 nodos reales (theory + practice) a partir de los apuntes cuando no hay IA externa."""
    segments = _group_chunks_avoiding_generic_titles(chunks)
    if not segments:
        segments = [(course_title, f"Conceptos fundamentales de {course_title}.")]

    while len(segments) < 6:
        idx = len(segments) + 1
        base_title, base_text = segments[(idx - 1) % max(1, len(segments))]
        segments.append((f"{base_title} · Profundizacion {idx}", base_text))

    selected = segments[:8]
    theory_count = max(4, len(selected) - 2)
    course_has_code = any(
        _text_contains_code_signals(f"{c.section_title}\n{c.content}", default_language)
        for c in chunks
    )
    nodes: list[dict[str, Any]] = []

    for i, (sec_title, text_snippet) in enumerate(selected, start=1):
        is_theory = i <= theory_count
        branch = "theory" if is_theory else "practice"
        nid = f"N{i}"
        if is_theory:
            # Organizar teoria en 3 columnas paralelas (2 niveles por columna) en vez de 1 torre vertical
            col_idx = ((i - 1) // 2) + 1
            if i % 2 == 1:
                parents: list[str] = []
            else:
                parents = [f"N{i - 1}"]
            block = f"Bloque {col_idx} · Fundamentos Teoricos"
        else:
            parents = ["N1"] if i == theory_count + 1 else [f"N{i - 1}"]
            block = "Bloque Practico · Examenes y Casos"
        raw_sec = re.sub(r"^(Seccion|Pagina|Slide)\s+\d+[:\s]*", "", sec_title).strip()
        clean_title = _sanitize_title(raw_sec, f"Concepto {i}")
        if is_theory:
            title = _truncate_clean(clean_title, 70)
        elif engine_type == "language_studio" and i == len(selected):
            title = "Taller Oral · Simulador Speaking e Integración"
        else:
            title = f"Taller Practico: {_truncate_clean(clean_title, 58)}"

        key_phrases = [
            s.strip().rstrip(".")
            for s in re.split(r"[.;]\s+|\n+", text_snippet)
            if len(s.strip()) >= 20 and _is_valid_title(s)
        ][:3]
        while len(key_phrases) < 2:
            key_phrases.append(f"Explica el rol de {title} dentro de {course_title}")

        story_script = _build_fallback_story(
            explanation_style=explanation_style,
            title=title,
            course_title=course_title,
            world_metaphor=world_metaphor,
            text_snippet=text_snippet,
            key_phrases=key_phrases,
            engine_type=engine_type,
            default_language=default_language,
            branch=branch,
        )
        q_text = _build_fallback_question(
            question_style=question_style,
            title=title,
            course_title=course_title,
            world_metaphor=world_metaphor,
        )

        if engine_type == "language_studio":
            eval_prompts = _build_fallback_language_studio_prompts(
                branch=branch,
                title=title,
                course_title=course_title,
                key_phrases=key_phrases,
                node_index=i,
            )
        elif engine_type == "math_lab":
            eval_prompts = _build_fallback_math_lab_prompts(
                branch=branch,
                title=title,
                course_title=course_title,
                key_phrases=key_phrases,
                node_index=i,
            )
        elif engine_type == "code_lab" and (
            _text_contains_code_signals(text_snippet, default_language)
            if branch == "theory"
            else course_has_code
        ):
            eval_prompts = _build_fallback_code_lab_prompts(
                branch=branch,
                title=title,
                course_title=course_title,
                world_metaphor=world_metaphor,
                question_style=question_style,
                key_phrases=key_phrases,
                default_language=default_language,
                node_index=i,
            )
        elif branch == "practice":
            eval_prompts = _build_fallback_concept_practice_prompts(
                title=title,
                course_title=course_title,
                world_metaphor=world_metaphor,
                question_style=question_style,
                key_phrases=key_phrases,
            )
        else:
            eval_prompts = [
                {
                    "id": "q1",
                    "question": q_text,
                    "rubric_points": [p[:160] for p in key_phrases[:3]],
                    "challenge_type": "concept",
                    "language": default_language if engine_type == "code_lab" else "text",
                    "starter_code": None,
                }
            ]

        nodes.append(
            {
                "id": nid,
                "parent_ids": parents,
                "branch": branch,
                "block": block,
                "title": title,
                "summary": f"Comprension aplicada de {title} en el contexto de {course_title}.",
                "story_script": story_script,
                "eval_prompts": eval_prompts,
                "storyboard_ref": None,
            }
        )

    return nodes


def _uniform_sample_indices(n: int, k: int) -> list[int]:
    """Devuelve k indices distribuidos uniformemente en [0, n-1], incluyendo siempre 0 y n-1."""
    if n <= 0 or k <= 0:
        return []
    if k >= n:
        return list(range(n))
    if k == 1:
        return [0]
    raw = [round(i * (n - 1) / (k - 1)) for i in range(k)]
    return list(dict.fromkeys(raw))


def _sample_chunks_with_stats(
    chunks: list[ExtractedChunk],
    *,
    max_chunks: int = 48,
    max_chars: int = 36000,
) -> tuple[str, dict[str, Any]]:
    """Muestrea uniformemente todos los archivos con cuota dinamica y reporta cobertura exacta."""
    total_chunks = len(chunks)
    total_chars = sum(len(c.content) for c in chunks)
    if total_chunks == 0:
        return (
            "",
            {
                "total_chunks": 0,
                "sampled_chunks": 0,
                "total_chars": 0,
                "sampled_chars": 0,
                "coverage_pct": 100,
                "coverage_warning": None,
            },
        )

    by_file: dict[str, list[ExtractedChunk]] = {}
    for ch in chunks:
        by_file.setdefault(ch.source_file, []).append(ch)

    file_list = list(by_file.values())
    file_queues: list[list[ExtractedChunk]] = []

    if total_chunks <= max_chunks:
        # Todos los chunks caben en el presupuesto: incluir 100% sin descartar ninguno
        for file_chunks in file_list:
            file_queues.append(list(file_chunks))
    else:
        per_file_cap = min(max_chunks, max(8, max_chunks // max(1, len(file_list))))
        for file_chunks in file_list:
            if len(file_chunks) <= per_file_cap:
                file_queues.append(list(file_chunks))
            else:
                indices = _uniform_sample_indices(len(file_chunks), per_file_cap)
                file_queues.append([file_chunks[i] for i in indices])

        # Si hay muchos archivos y la suma de colas supera max_chunks, re-muestrear
        # proporcionalmente conservando inicio (0) y fin (n-1) en cada archivo
        if sum(len(q) for q in file_queues) > max_chunks:
            num_files = len(file_list)
            base_budget = max(1, max_chunks // num_files)
            rem = max(0, max_chunks - base_budget * num_files)
            rebalanced: list[list[ExtractedChunk]] = []
            for idx, file_chunks in enumerate(file_list):
                target_k = base_budget + (1 if idx < rem else 0)
                if len(file_chunks) <= target_k:
                    rebalanced.append(list(file_chunks))
                else:
                    indices = _uniform_sample_indices(len(file_chunks), target_k)
                    rebalanced.append([file_chunks[i] for i in indices])
            file_queues = rebalanced

    selected: list[ExtractedChunk] = []
    while file_queues and len(selected) < max_chunks:
        next_queues: list[list[ExtractedChunk]] = []
        for q in file_queues:
            if q and len(selected) < max_chunks:
                selected.append(q.pop(0))
            if q:
                next_queues.append(q)
        file_queues = next_queues

    prefixes = [f"[{c.source_file} - {c.section_title}]: " for c in selected]
    full_items = [f"{p}{c.content}" for p, c in zip(prefixes, selected, strict=True)]
    full_joined = "\n\n".join(full_items)

    if len(full_joined) <= max_chars:
        digest_text = full_joined
        sampled_chunks = len(selected)
        sampled_chars = sum(len(c.content) for c in selected)
    else:
        overhead = sum(len(p) for p in prefixes) + 2 * max(0, len(selected) - 1)
        avail_content = max(0, max_chars - overhead)
        allocations = [0] * len(selected)
        remaining_indices = list(range(len(selected)))
        remaining_budget = avail_content
        while remaining_indices and remaining_budget > 0:
            share = max(1, remaining_budget // len(remaining_indices))
            next_remaining: list[int] = []
            used_round = 0
            for idx in remaining_indices:
                c_len = len(selected[idx].content)
                give = min(c_len - allocations[idx], share)
                allocations[idx] += give
                used_round += give
                if allocations[idx] < c_len:
                    next_remaining.append(idx)
            remaining_budget -= used_round
            if used_round == 0:
                break
            remaining_indices = next_remaining

        parts_out: list[str] = []
        used_total = 0
        sampled_chunks = 0
        sampled_chars = 0
        for idx, (prefix, c) in enumerate(zip(prefixes, selected, strict=True)):
            sep_len = 2 if parts_out else 0
            if used_total + sep_len + len(prefix) >= max_chars:
                break
            remaining_for_item = max_chars - used_total - sep_len - len(prefix)
            cap = allocations[idx] if allocations[idx] > 0 else remaining_for_item
            snippet = c.content[: min(cap, remaining_for_item)]
            if not snippet and c.content:
                break
            item = f"{prefix}{snippet}"
            parts_out.append(item)
            used_total += sep_len + len(item)
            sampled_chunks += 1
            sampled_chars += len(snippet)
        digest_text = "\n\n".join(parts_out)

    coverage_pct = min(100, round(sampled_chars * 100 / max(1, total_chars)))
    coverage_warning: str | None = None
    if coverage_pct < 85:
        coverage_warning = (
            f"Todo el texto ({total_chunks} secciones) quedó indexado en el buscador y Chat Tutor, "
            f"pero el árbol se sintetizó desde una muestra del {coverage_pct}% del material. "
            "Para máxima profundidad por unidad (o antes de publicar como Pack), divide el material "
            "extenso en tandas usando Agregar al árbol."
        )

    stats = {
        "total_chunks": total_chunks,
        "sampled_chunks": sampled_chunks,
        "total_chars": total_chars,
        "sampled_chars": sampled_chars,
        "coverage_pct": coverage_pct,
        "coverage_warning": coverage_warning,
    }
    return digest_text, stats


def _sample_chunks_balanced(
    chunks: list[ExtractedChunk],
    *,
    max_chunks: int = 48,
    max_chars: int = 36000,
) -> str:
    """Wrapper retrocompatible que devuelve solo el texto muestreado balanceado."""
    digest_text, _ = _sample_chunks_with_stats(chunks, max_chunks=max_chunks, max_chars=max_chars)
    return digest_text


def _natural_sort_key(text: str) -> tuple[tuple[tuple[int, int | str], ...], str]:
    """Clave de orden natural numerico ('01', '02', ..., '10', '11') sin errores de comparacion de tipos."""
    parts = tuple(
        (0, int(tok)) if tok.isdigit() else (1, tok.lower())
        for tok in re.split(r"(\d+)", text)
        if tok
    )
    return (parts, text.lower())


def _group_chunks_into_batches(
    chunks: list[ExtractedChunk],
    *,
    batch_max_chunks: int = 55,
    batch_max_chars: int = 34000,
    max_batches: int = 6,
) -> list[list[ExtractedChunk]]:
    """Agrupa chunks en 1..max_batches lotes contiguos preservando orden natural numerico de archivos."""
    if not chunks:
        return []

    by_file: dict[str, list[ExtractedChunk]] = {}
    for ch in chunks:
        by_file.setdefault(ch.source_file, []).append(ch)

    sorted_filenames = sorted(by_file.keys(), key=_natural_sort_key)
    file_groups: list[list[ExtractedChunk]] = [by_file[fname] for fname in sorted_filenames]
    ordered_chunks: list[ExtractedChunk] = [c for grp in file_groups for c in grp]

    total_chunks = len(ordered_chunks)
    total_chars = sum(len(c.content) for c in ordered_chunks)
    if total_chunks <= batch_max_chunks and total_chars <= batch_max_chars:
        return [ordered_chunks]

    # Construir unidades atomicas: archivos intactos si caben en 1 lote, o sub-tramos contiguos si un archivo es gigante
    units: list[list[ExtractedChunk]] = []
    for grp in file_groups:
        g_chars = sum(len(c.content) for c in grp)
        if len(grp) <= batch_max_chunks and g_chars <= batch_max_chars:
            units.append(grp)
        else:
            sub: list[ExtractedChunk] = []
            sub_chars = 0
            for ch in grp:
                ch_len = len(ch.content)
                if sub and (len(sub) + 1 > batch_max_chunks or sub_chars + ch_len > batch_max_chars):
                    units.append(sub)
                    sub = [ch]
                    sub_chars = ch_len
                else:
                    sub.append(ch)
                    sub_chars += ch_len
            if sub:
                units.append(sub)

    # Empaquetado contiguo respetando batch_max_chunks y batch_max_chars
    batches: list[list[ExtractedChunk]] = []
    cur_batch: list[ExtractedChunk] = []
    cur_chars = 0
    for unit in units:
        u_chunks = len(unit)
        u_chars = sum(len(c.content) for c in unit)
        if cur_batch and (
            len(cur_batch) + u_chunks > batch_max_chunks
            or cur_chars + u_chars > batch_max_chars
        ):
            batches.append(cur_batch)
            cur_batch = list(unit)
            cur_chars = u_chars
        else:
            cur_batch.extend(unit)
            cur_chars += u_chars
    if cur_batch:
        batches.append(cur_batch)

    if len(batches) <= max_batches:
        return batches

    # Si supera max_batches (> ~204k chars), repartir equitativamente entre max_batches lotes contiguos
    items: list[list[ExtractedChunk]] = (
        file_groups if len(file_groups) >= max_batches else [[c] for c in ordered_chunks]
    )
    n_items = len(items)
    item_weights = [max(1, sum(len(c.content) for c in it)) for it in items]
    rem_weight = sum(item_weights)
    balanced: list[list[ExtractedChunk]] = []
    idx = 0
    for b in range(max_batches):
        buckets_left = max_batches - b
        if buckets_left == 1:
            tail = [c for it in items[idx:] for c in it]
            if tail:
                balanced.append(tail)
            break
        target = rem_weight / buckets_left
        bucket: list[ExtractedChunk] = []
        bucket_w = 0
        while idx <= n_items - buckets_left:
            w = item_weights[idx]
            if (
                bucket
                and bucket_w + w > target
                and (bucket_w >= target * 0.65 or (target - bucket_w) < (bucket_w + w - target))
            ):
                break
            bucket.extend(items[idx])
            bucket_w += w
            rem_weight -= w
            idx += 1
        if bucket:
            balanced.append(bucket)

    return balanced


def _code_lab_comment_placeholder(language: str) -> str:
    lang = language if language in _CODE_LANGUAGES else "java"
    if lang == "sql":
        return "-- Implementa tu consulta SQL aquí"
    if lang == "python":
        return "# Implementa tu solución en Python aquí"
    if lang == "r":
        return "# Implementa tu solución en R aquí"
    if lang == "c":
        return "/* Implementa tu solución en C aquí */"
    return "// Implementa tu solución en Java aquí"


def _code_lab_architect_rules(default_language: str) -> str:
    lang = default_language if default_language in _CODE_LANGUAGES else "java"
    placeholder = _code_lab_comment_placeholder(lang)
    return (
        f"\nMODO ESPECIAL `code_lab` ACTIVO (Lenguaje dominante: `{lang}`):\n"
        f"- BLOQUE DE CODIGO EN `story_script` (SOLO EN `branch: \"theory\"` cuando el apunte del tema incluye codigo): "
        f"Cuando el tema del nodo `theory` involucra codigo, sintaxis o implementacion real en `{lang}`, incluye en "
        f"`story_script` 1 ejemplo de codigo real corto y limpio (10 a 22 lineas) en un bloque Markdown cercado "
        f"(```{lang} ... ```) — o hasta 2 micro-fragmentos de 4 a 8 lineas si contrastan un error vs. su correccion — "
        f"que enseñe explicitamente la sintaxis y mecanismos evaluados. Si el nodo `theory` es puramente conceptual o "
        f"matematico sin codigo en los apuntes, NO inventes codigo desconectado.\n"
        f"- En cada nodo `branch: \"theory\"` (Leccion): genera 2 a 3 `eval_prompts` estrictamente sobre ese concepto. "
        f"Si el apunte de ese tema contiene codigo o ejercicios de implementacion, combina 1 pregunta conceptual "
        f"(`\"challenge_type\": \"concept\"`, `\"starter_code\": null`) + 1 a 2 desafios de codigo reales "
        f"(`\"challenge_type\": \"trace\" | \"debug\" | \"implement\"`, `\"language\": \"{lang}\"`). "
        f"Si el tema del nodo es puramente conceptual/teorico, genera 2 a 3 preguntas `\"concept\"` rigurosas.\n"
        f"- En cada nodo `branch: \"practice\"` (Taller / Simulacro / Laboratorio): PROHIBIDO escribir clase teorica larga "
        f"en `story_script` (solo briefing accionable de 2 a 4 lineas indicando objetivo, escenario y conceptos integrados). "
        f"A cambio, genera 6 a 8 desafios practicos variados (`\"challenge_type\": \"debug\"`, `\"implement\"`, `\"trace\"` "
        f"o `\"concept\"` segun el material de sus `parent_ids`, `\"language\": \"{lang}\"`) estilo certamen universitario.\n"
        f"- REGLA ESTRICTA DE `starter_code` Y `question`:\n"
        f"  * `debug` y `trace`: SI incluyen el codigo completo necesario en `starter_code` (con el bug concreto a "
        f"corregir o el fragmento completo a trazar paso a paso), SIEMPRE formateado en multiples lineas con `\\n` "
        f"e indentacion de 2 o 4 espacios (PROHIBIDO entregar el codigo en una sola linea).\n"
        f"  * PROHIBIDO DUPLICAR CODIGO EN `question`: Cuando exista `starter_code` (`debug` o `trace`), `question` "
        f"NUNCA debe repetir ni incluir el codigo (solo debe indicar la tarea: que bug corregir o que trazar).\n"
        f"  * `implement` en nodos basicos/intermedios: `starter_code` DEBE ir vacio (`\"\"`) o solo un comentario de 1 linea "
        f"(`{placeholder}`) — PROHIBIDO regalar el esqueleto resuelto de la clase/funcion/script con `TODO`.\n"
        f"  * `implement` en nodos avanzados (patrones de diseno, pipelines, integraciones): solo puede incluir "
        f"estructuras auxiliares de contexto que el estudiante usara, NUNCA el esqueleto ya resuelto del metodo o "
        f"funcion que debe construir.\n"
    )


def _language_studio_architect_rules() -> str:
    return (
        "\nMODO ESPECIAL `language_studio` ACTIVO (Ingles universitario — Unidades Tematico-Situacionales + Talleres Integrados):\n"
        "- ARQUITECTURA DE LA COPA (`branch: \"theory\"`) EN UNIDADES TEMATICO-SITUACIONALES INTEGRADAS:\n"
        "  * Organiza los nodos `theory` en **Unidades Tematico-Situacionales** que fusionen la Gramatica al servicio del "
        "Vocabulario situacional del apunte (ejemplos de nomenclatura: `U1 · Presentarme y Familia (To be)`, "
        "`U2 · Estudios y Trabajo (Present Simple + Jobs/Study)`, `U3 · Rutina y Tecnologia (Have got + Routines/Tech)`, "
        "`U4 · Comida y Restaurante (Quantifiers + Food)`, `U5 · Casa y Ciudad (There is/are + Furniture/Places)`).\n"
        "  * PROHIBIDO crear nodos con titulos crudos de subtitulos repetidos como `\"Core Structures\"`, "
        "`\"Common Spanish-Speaker Traps\"`, `\"Essential Uses\"`, `\"Examples\"` o copiar nombres literales de archivos PDF/MD.\n"
        "  * En cada nodo `theory`: escribe un `story_script` bilingue completo en espanol claro y conversado (2 a 3 parrafos "
        "fluidos sin listas sueltas) con las **reglas gramaticales y de vocabulario clave en `**negrita**`**, estructuras "
        "**afirmativa, negativa e interrogativa**, **trampas tipicas de hispanohablantes** (L1-ES), **1 tabla Markdown "
        "visual compacta** (3-5 columnas, 3-6 filas, ej. `| Pronombre | Afirmativo | Negativo | Pregunta |`, "
        "`| Cuantificador | Tipo | Uso | Ejemplo |` o `| Forma | Uso | Ejemplo | Trampa ES->EN |`) en vez de amontonar "
        "conjugaciones entre parentesis, y ejemplos concretos en ingles (en un bloque ```en ... ```). Incluye **2 a 3 "
        "`eval_prompts`** estrictamente enfocados en esa unidad.\n"
        "- ARQUITECTURA DE LAS RAICES (`branch: \"practice\"`) EN TALLERES INTEGRADOS + SIMULADOR SPEAKING:\n"
        "  * PROHIBIDO repetir una clase teorica larga en `story_script`; en `practice`, `story_script` guarda UNICAMENTE "
        "un **briefing corto y accionable de 2 a 4 lineas** (objetivo del taller, situacion comunicativa y que unidades "
        "de sus `parent_ids` integra).\n"
        "  * En cada nodo `practice`, genera **6 a 8 retos integrados** (`eval_prompts`, `\"language\": \"en\"`, "
        "`\"starter_code\": null`) mezclando las 4 mecanicas interactivas (`word_order`, `categorize`, `find_error`, "
        "`dictation`) + `fill_blank`, `translate` y `speaking_prompt`, atacando interferencia real espanol->ingles.\n"
        "  * Incluye SIEMPRE al menos **1 nodo raiz explicito de Simulador Speaking / Integracion Oral** "
        "(ej. `Taller Oral · Simulador Speaking e Integracion`).\n"
        "- CONTRATO DE `interaction_data` PARA RETOS INTERACTIVOS (`\"language\": \"en\"`, `\"starter_code\": null`):\n"
        "  1. `\"challenge_type\": \"word_order\"` (armar oracion descartando distractores L1-ES): DEBE incluir "
        "`\"interaction_data\": {\"tiles\": [>=4 bloques de la oracion valida en orden], \"distractors\": [1-2 distractores reales "
        "como do/does, is/are, much/many, go/goes, have/has], \"hint_es\": \"breve pista en espanol\"}`.\n"
        "  2. `\"challenge_type\": \"categorize\"` (clasificar expresiones por regla o situacion): DEBE incluir "
        "`\"interaction_data\": {\"categories\": [>=2 categorias funcionales], \"items\": [>=4 bloques de texto], "
        "\"expected_map\": {\"item\": \"categoria\"}}`.\n"
        "  3. `\"challenge_type\": \"find_error\"` (detectar y corregir error L1-ES o validar si esta correcta): DEBE incluir "
        "`\"interaction_data\": {\"sentence\": \"oracion en ingles\", \"tokens\": [>=4 tokens], \"allow_no_error\": true, "
        "\"error_token\": \"token\"|null, \"correction\": \"forma natural\"|null}`.\n"
        "  4. `\"challenge_type\": \"dictation\"` (comprension auditiva y transcripcion con edge-tts): DEBE incluir "
        "`\"interaction_data\": {\"audio_text\": \"frase en ingles no vacia\", \"accent\": \"us\"|\"gb\"|\"au\", "
        "\"hint_es\": \"breve instruccion en espanol\", \"vocab_hints\": [1-3 palabras A1 poco comunes o de ortografia dificil, "
        "p.ej. roommate; NUNCA basicas como library/house] (opcional)}`. PROHIBIDO escribir `audio_text` ni la frase en ingles "
        "dentro de `question` (solo indica escuchar y transcribir en ingles).\n"
        "  5. `\"fill_blank\"`, `\"translate\"` y `\"speaking_prompt\"` (`\"interaction_data\": null`): completar huecos con `___`, "
        "traducir 1-2 oraciones naturales al ingles y responder preguntas abiertas en 3-4 oraciones.\n"
        "  6. REGLAS DE CALIDAD (v1.5.5): (a) `find_error`: MAXIMO 1 error atomico por oracion (NUNCA 2 simultaneos, p.ej. "
        "concordancia + cuantificador en 'There is any books'), evaluando estrictamente la gramatica/vocabulario del nodo actual; "
        "`allow_no_error` siempre `true`. (b) `translate`: la oracion fuente va en ESPANOL (p.ej. Traduce al ingles: "
        "\"Estudio ingles todas las tardes.\"), NUNCA ya en ingles. (c) `speaking_prompt`: el enunciado nombra 2-3 puntos "
        "concretos a responder y puede incluir `\"interaction_data\": {\"question_es\": \"traduccion natural al espanol\"}`. "
        "(d) PROHIBIDO numerar `question` ('1. ', '5. ') y repetir preguntas con el mismo texto dentro del nodo.\n"
    )


def _math_lab_architect_rules(default_language: str) -> str:
    hybrid_clause = (
        f"- NODO HIBRIDO OPCIONAL (lenguaje detectado: `{default_language}`): Si y SOLO SI los chunks de un nodo "
        f"contienen codigo real en `{default_language}`, puedes incluir como maximo 1 reto opcional de codigo "
        f"(`\"challenge_type\": \"debug\" | \"implement\" | \"trace\"`, `\"language\": \"{default_language}\"`) junto a "
        f"los retos matematicos. PROHIBIDO inventar codigo o retos de programacion en nodos cuyos apuntes no tengan codigo real.\n"
        if default_language in _CODE_LANGUAGES
        else "- PROHIBIDO ABSOLUTO inventar bloques de codigo o retos de programacion (`debug`/`implement`/`trace`): este ramo es cuantitativo puro (`\"language\": \"text\"`, `\"starter_code\": null`).\n"
    )
    return (
        "\nMODO ESPECIAL `math_lab` ACTIVO (Matematicas / Estadistica / Fisica / Economia y Finanzas / Optimizacion):\n"
        "- EJEMPLOS RESUELTOS PASO A PASO Y FORMULAS LATEX EN `story_script` (SOLO EN `branch: \"theory\"`):\n"
        "  * Explica cada tema combinando intuicion + ecuacion formal en bloque `$$...$$` + 1 ejemplo numérico o algebraico resuelto paso a paso "
        "que muestre que significa cada variable, sus unidades y la trampa tipica de signo, escala o despeje.\n"
        "  * USA EXCLUSIVAMENTE `$...$` para expresiones matematicas inline y `$$...$$` para ecuaciones centrales "
        "(PROHIBIDO usar `\\(...\\)` o `\\[...\\]`). Escribe montos monetarios normalmente (ej. `$100.000`, `$120.000`) sin encerrar prosa dentro de `$`.\n"
        "  * PROHIBIDO mezclar comandos LaTeX (`\\ln`, `\\frac`, `\\sum`, `\\log_2`, `\\bar`) dentro de backticks `` `...` `` "
        "(los backticks son SOLO para sintaxis real de programacion, nunca para formulas matematicas).\n"
        "  * PROHIBIDO mencionar jerga interna del prompt, etiquetas en ingles de plantilla o nombres de campos (`rubric`, `story_script`, `interaction_data`, `challenge_type`) en texto visible al estudiante.\n"
        "  * Cuando convenga comparar modelos, formulas o distribuciones, incluye 1 tabla Markdown compacta.\n"
        "- ARQUITECTURA Y CUOTAS MINIMAS DE RETOS (`eval_prompts`, `\"language\": \"text\"`, `\"starter_code\": null`):\n"
        "  * En `branch: \"theory\"` (2 a 3 `eval_prompts`): incluye AL MENOS 1 reto estructurado (`numeric_solve`, `step_derivation` o `math_error`) "
        "combinado con `concept` (discriminacion de modelos: cuando aplica un metodo vs otro, supuestos e interpretacion).\n"
        "  * En `branch: \"practice\"` (Taller / Simulacro de Certamen): `story_script` es SOLO un briefing de 2 a 4 lineas "
        "y genera **5 a 8 `eval_prompts`** con AL MENOS 3 retos estructurados (>= 50%) combinando `numeric_solve`, `step_derivation` y `math_error`, y MAXIMO 2 a 3 `concept`.\n"
        "- CONTRATO DE `interaction_data` Y REGLAS DE CALIDAD:\n"
        "  1. `\"challenge_type\": \"numeric_solve\"` (calculo numerico/estadistico/financiero verificable): DEBE incluir "
        "`\"interaction_data\": {\"expected_value\": <numero float o int exacto>, \"tolerance_rel\": 0.02, \"tolerance_abs\": 0.0001, "
        "\"unit\": \"unidad fisica/monetaria opcional ej. CLP, %, m/s\" (usar null u omitir si es adimensional como probabilidad o z-score), \"requires_steps\": true}`. "
        "OBLIGATORIO usar DATOS NUMERICOS NUEVOS (NUNCA copiar los mismos numeros del ejemplo resuelto de `story_script`).\n"
        "  2. `\"challenge_type\": \"step_derivation\"` (planteamiento/desarrollo algebraico, probabilistico u optimizacion): "
        "incluye `\"interaction_data\": {\"expected_latex\": \"expresion o ecuacion matematica pura en LaTeX\", \"variables\": [\"x\", \"r\"]}`. "
        "PROHIBIDO usar `step_derivation` para pedir comandos de programacion de 1 linea (R/Python/SQL como `p <- p[p > 0]` o `pbinom(...)`) "
        "y PROHIBIDO mezclar codigo con comandos LaTeX (`-sum(p * \\log_2(p))`) en `expected_latex`/`correction_latex`.\n"
        "  3. `\"challenge_type\": \"math_error\"` (analisis de error: cazar el paso erroneo y corregirlo): DEBE incluir "
        "`\"interaction_data\": {\"steps\": [\"Paso 1: <expresion o calculo concreto>\", \"Paso 2: ...\", \"Paso 3: ...\"], \"error_step_index\": <indice 0-based (0=Paso 1, 1=Paso 2...) o null>, "
        "\"correction_latex\": \"paso corregido en LaTeX puro\", \"allow_no_error\": true}`. "
        "Cada paso DEBE mostrar expresiones o calculos concretos (NUNCA etiquetas abstractas de 2 palabras como 'Paso 1: Funcion acumulada'); "
        "PROHIBIDO spoilear el error dentro de `question`; verifica que `error_step_index` (0-based) apunte exactamente al paso defectuoso; "
        "NUNCA inventes falsedades sobre funciones reales (ej. `var(x)` en R divide por `n-1`, no por `n`).\n"
        "  4. `\"challenge_type\": \"concept\"` (`\"interaction_data\": null`): discriminacion de modelos, supuestos, "
        "interpretacion economica/fisica/estadistica de parametros.\n"
        f"{hybrid_clause}"
    )


def _generate_nodes_with_ai(
    *,
    course_code: str,
    course_title: str,
    world_metaphor: str,
    chunks: list[ExtractedChunk],
    preferred_provider: str = "auto",
    explanation_style: str = "narrative",
    question_style: str = "direct",
    engine_type: str = "concept_tree",
    default_language: str = "text",
    digest_text: str | None = None,
    warnings_out: list[str] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Usa ai_router para sintetizar un arbol profundo de 8..16 nodos (copa theory + raices practice/examenes)."""
    if digest_text is None:
        digest_text = _sample_chunks_balanced(chunks)
    files_list = sorted({c.source_file for c in chunks})
    exp_rule = explanation_style_instruction(explanation_style, world_metaphor)
    q_rule = question_style_instruction(question_style, world_metaphor)
    if engine_type == "language_studio":
        engine_extra = _language_studio_architect_rules()
        lang_hint = "en"
    elif engine_type == "math_lab":
        engine_extra = _math_lab_architect_rules(default_language)
        lang_hint = default_language if default_language in _CODE_LANGUAGES else "text"
    elif engine_type == "code_lab":
        engine_extra = _code_lab_architect_rules(default_language)
        lang_hint = default_language
    else:
        engine_extra = ""
        lang_hint = "text"

    impl_placeholder = _code_lab_comment_placeholder(lang_hint)
    if engine_type == "language_studio":
        prompt_examples_json = (
            '        {"id": "q1", "question": "Ordena los bloques en ingles y descarta distractores.", "rubric_points": ["...", "..."], "challenge_type": "word_order", "language": "en", "starter_code": null, "interaction_data": {"tiles": ["She", "goes", "to", "university", "every", "morning"], "distractors": ["go", "does"], "hint_es": "3a persona singular en Present Simple"}},\n'
            '        {"id": "q2", "question": "Detecta y corrige el error tipico de hispanohablante.", "rubric_points": ["...", "..."], "challenge_type": "find_error", "language": "en", "starter_code": null, "interaction_data": {"sentence": "She don\'t study English on Mondays.", "tokens": ["She", "don\'t", "study", "English", "on", "Mondays."], "allow_no_error": true, "error_token": "don\'t", "correction": "doesn\'t"}},\n'
            '        {"id": "q3", "question": "Escucha el dictado en ingles y transcribe exactamente lo que oyes.", "rubric_points": ["...", "..."], "challenge_type": "dictation", "language": "en", "starter_code": null, "interaction_data": {"audio_text": "There aren\'t any notebooks on the desk.", "accent": "us", "hint_es": "Cuida la contraccion negativa y el plural."}},\n'
            '        {"id": "q4", "question": "Translate into natural English: \'Ella estudia todos los dias en la biblioteca.\'", "rubric_points": ["...", "..."], "challenge_type": "translate", "language": "en", "starter_code": null, "interaction_data": null}\n'
        )
    elif engine_type == "math_lab":
        prompt_examples_json = (
            '        {"id": "q1", "question": "Inviertes $100.000 hoy y recibes $121.000 en 2 anos con tasa $r = 10\\\\%$. Calcula el $VAN$.", "rubric_points": ["Plantea $VAN = -100.000 + \\\\frac{121.000}{(1+0.10)^2}$", "Obtiene $VAN = 0$ CLP"], "challenge_type": "numeric_solve", "language": "text", "starter_code": null, "interaction_data": {"expected_value": 0, "tolerance_rel": 0.02, "tolerance_abs": 0.01, "unit": "CLP", "requires_steps": true}},\n'
            '        {"id": "q2", "question": "Deriva la funcion $f(x) = 3x^2 + 2x - 5$ paso a paso.", "rubric_points": ["Aplica regla de la potencia", "Obtiene $f\'(x) = 6x + 2$"], "challenge_type": "step_derivation", "language": "text", "starter_code": null, "interaction_data": {"expected_latex": "f\'(x) = 6x + 2", "variables": ["x"]}},\n'
            '        {"id": "q3", "question": "Identifica el paso erroneo en el calculo del valor presente y corrigelo.", "rubric_points": ["Detecta el error en el Paso 2", "Divide por $(1+r)$ en vez de multiplicar"], "challenge_type": "math_error", "language": "text", "starter_code": null, "interaction_data": {"steps": ["Paso 1: $VP = \\\\frac{110.000}{1+0.10}$", "Paso 2: $VP = 110.000 \\\\times 1.10$", "Paso 3: $VP = 121.000$"], "error_step_index": 1, "correction_latex": "VP = \\\\frac{110.000}{1.10} = 100.000", "allow_no_error": true}}\n'
        )
    else:
        prompt_examples_json = (
            f'        {{"id": "q1", "question": "...", "rubric_points": ["...", "..."], "challenge_type": "concept", "language": "{lang_hint}", "starter_code": null}},\n'
            f'        {{"id": "q2", "question": "...", "rubric_points": ["...", "..."], "challenge_type": "debug", "language": "{lang_hint}", "starter_code": "..."}},\n'
            f'        {{"id": "q3", "question": "...", "rubric_points": ["...", "..."], "challenge_type": "implement", "language": "{lang_hint}", "starter_code": "{impl_placeholder}"}}\n'
        )

    system_prompt = (
        "Eres el Arquitecto Pedagogico de Brotal. Convierte apuntes universitarios en un Arbol de Habilidades "
        "JSON profundo y exigente con ENTRE 8 Y 16 NODOS (si el material es muy corto, minimo 6):\n"
        "- COPA SUPERIOR (`branch: \"theory\"`, Lecciones): entre 6 y 11 nodos conceptuales organizados en **3 a 4 ramas/bloques "
        "paralelos** (PROHIBIDO formar una sola torre vertical de 1 columna). El primer nodo de cada bloque principal "
        "DEBE llevar `parent_ids: []` para salir directo desde el nucleo central, y cada columna/bloque crece solo "
        "2 a 3 niveles hacia arriba.\n"
        "- RAICES INFERIORES (`branch: \"practice\"`, Talleres / Simulacros): entre 3 y 5 nodos explicitos de EXAMENES, "
        "TALLERES, LABS o SIMULACROS (ej. 'Examen Parcial 1 · ...', 'Taller Practico · ...', 'Simulacro Examen Final'), "
        "conectados en `parent_ids` a los nodos 'theory' que ponen a prueba.\n"
        "REGLAS OBLIGATORIAS:\n"
        f"1. SEPARACION ESTRICTA `theory` vs `practice`:\n"
        f"   - En `branch: \"theory\"` (Leccion): escribe un `story_script` completo siguiendo esta preferencia: {exp_rule} "
        "Incluye entre 2 y 3 `eval_prompts` estrictamente enfocados en ese concepto.\n"
        "   - En `branch: \"practice\"` (Taller / Simulacro): PROHIBIDO escribir una clase teorica larga en `story_script`. "
        "Guarda UNICAMENTE un **briefing corto y accionable de 2 a 4 lineas** (objetivo del taller, escenario y que combina "
        "de sus `parent_ids`). A cambio, genera **6 a 8 `eval_prompts` variados e integradores** mezclando los conceptos de "
        "sus `parent_ids`.\n"
        "2. DESTACADOS VISUALES EN `story_script`: En `theory`, marca entre 3 y 6 conceptos, reglas o palabras clave "
        "fundamentales con `**negrita**` (ej. `**polimorfismo dinamico**`, `**@Override**`, `**pasa por valor**`).\n"
        "3. CONTRATO ESTRICTO DE COBERTURA EXPLICACION <-> PREGUNTAS: En nodos `theory`, el `story_script` DEBE explicar de "
        "forma explicita y suficiente TODOS los conceptos, sintaxis, anotaciones y `rubric_points` que se evaluaran en "
        "`eval_prompts` de ese nodo. PROHIBIDO exigir en `eval_prompts` conceptos, formulas, reglas o sintaxis que no "
        "aparezcan explicados en el `story_script` de ESTE nodo; y en nodos `practice`, cada pregunta SOLO puede evaluar "
        "conceptos, formulas o funciones efectivamente explicados en el `story_script` de sus `parent_ids` de ESE MISMO bloque "
        "(PROHIBIDO copiar preguntas globales del archivo fuente que pertenezcan a secciones de otro bloque o a temas omitidos).\n"
        "   - PROHIBIDO mencionar jerga interna del prompt, etiquetas en ingles de plantilla o nombres de campos (`rubric`, `story_script`, `interaction_data`, "
        "`challenge_type`) en texto visible al estudiante.\n"
        "   - Para matematica usa EXCLUSIVAMENTE `$...$` y `$$...$$` (PROHIBIDO `\\(...\\)` y `\\[...\\]`) y NUNCA pongas "
        "comandos LaTeX (`\\ln`, `\\frac`, `\\sum`, `\\log_2`, `\\bar`) dentro de backticks `` `...` ``.\n"
        "4. Ningun titulo (`title`) puede ser una linea separadora (`---`, `===`, `***`), ni tener menos de 3 caracteres "
        "alfanumericos, ni repetir subtitulos genericos crudos ('Core Structures', 'Essential Uses', 'Common Spanish-Speaker Traps').\n"
        "5. Los nodos iniciales de los 3 a 4 bloques 'theory' llevan `parent_ids: []`. Los siguientes niveles de cada bloque "
        "conectan `parent_ids` al nodo inferior de su bloque formando 3 a 4 columnas paralelas de 2 a 3 niveles.\n"
        f"6. Estilo de `eval_prompts`: {q_rule} Cada pregunta lleva 2 a 3 `rubric_points` concretos y verificables "
        "(2 a 3 preguntas en `theory`, 6 a 8 ejercicios variados e integradores en `practice`).\n"
        "7. Cubre TODOS los archivos entregados, no solo el primero.\n"
        f"{engine_extra}"
        "Responde UNICAMENTE JSON valido con la clave `nodes`:\n"
        "{\n"
        '  "world_metaphor": "...",\n'
        '  "nodes": [\n'
        "    {\n"
        '      "id": "T1",\n'
        '      "parent_ids": [],\n'
        '      "branch": "theory",\n'
        '      "block": "Bloque 1 · Fundamentos",\n'
        '      "title": "...",\n'
        '      "summary": "...",\n'
        '      "story_script": "Parrafo 1...\\n\\nParrafo 2...",\n'
        '      "eval_prompts": [\n'
        f"{prompt_examples_json}"
        "      ]\n"
        "    }\n"
        "  ]\n"
        "}"
    )
    user_prompt = (
        f"Codigo: {course_code}\n"
        f"Ramo: {course_title}\n"
        f"Motor de estudio: {engine_type} (lenguaje: {lang_hint})\n"
        f"Estilo de explicacion: {explanation_style}\n"
        f"Estilo de preguntas: {question_style}\n"
        f"Metafora del mundo sugerida: {world_metaphor}\n"
        f"Archivos subidos ({len(files_list)}): {', '.join(files_list)}\n\n"
        f"Apuntes muestreados de todos los archivos:\n{digest_text}"
    )

    try:
        comp = ai_router.complete_chat(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            preferred_provider=preferred_provider,
            json_mode=True,
            temperature=0.35,
            max_tokens=8192,
            timeout=90.0,
            allow_small_fallback=False,
        )
        parsed = extract_json_object(comp.text)
        raw_nodes = parsed.get("nodes")
        if not isinstance(raw_nodes, list) or len(raw_nodes) < 6:
            raise ValueError("El LLM devolvio menos de 6 nodos")

        normalized_nodes: list[dict[str, Any]] = []
        capped_nodes = raw_nodes[:16]
        valid_ids = {str(n.get("id") or f"N{idx+1}") for idx, n in enumerate(capped_nodes)}

        for idx, n in enumerate(capped_nodes):
            nid = str(n.get("id") or f"N{idx+1}")
            raw_parents = [str(p) for p in (n.get("parent_ids") or []) if str(p) in valid_ids and str(p) != nid]
            branch = "practice" if str(n.get("branch")).lower() == "practice" else "theory"
            if idx == 0:
                raw_parents = []
                branch = "theory"
            elif idx == len(capped_nodes) - 1 and not any(x.get("branch") == "practice" for x in normalized_nodes):
                branch = "practice"

            safe_title = _sanitize_title(str(n.get("title") or ""), f"Nodo {idx+1} · {course_title}")
            safe_block = _sanitize_title(
                str(n.get("block") or ""),
                "Bloque Practico" if branch == "practice" else "Bloque Conceptual",
            )

            raw_prompts = n.get("eval_prompts") or []
            prompt_cap = 10 if branch == "practice" else 5
            clean_prompts = [
                _normalize_prompt_item(
                    p,
                    p_idx=p_idx,
                    node_title=safe_title,
                    nid=nid,
                    engine_type=engine_type,
                    default_language=default_language,
                )
                for p_idx, p in enumerate(raw_prompts[:prompt_cap], start=1)
                if isinstance(p, dict)
            ]
            clean_prompts = finalize_eval_prompts(clean_prompts)

            if engine_type == "language_studio":
                has_lang_challenge = any(
                    cp.get("challenge_type") in LANGUAGE_CHALLENGE_TYPES
                    for cp in clean_prompts
                )
                if not has_lang_challenge:
                    clean_prompts = _build_fallback_language_studio_prompts(
                        branch=branch,
                        title=safe_title,
                        course_title=course_title,
                        key_phrases=[
                            f"Aplica con precisión las reglas gramaticales y vocabulario de {safe_title}",
                            "Respeta estructuras afirmativa, negativa e interrogativa en inglés",
                        ],
                        node_index=idx + 1,
                    )

            clean_story = _strip_bullet_lists(str(n.get("story_script") or ""))
            if not clean_prompts:
                if engine_type == "math_lab":
                    clean_prompts = _build_fallback_math_lab_prompts(
                        branch=branch,
                        title=safe_title,
                        course_title=course_title,
                        key_phrases=[
                            f"Plantea y resuelve cuantitativamente los conceptos de {safe_title}",
                            f"Verifica supuestos, unidades y signos en {course_title}",
                        ],
                        node_index=idx + 1,
                    )
                elif branch == "practice":
                    clean_prompts = _build_fallback_concept_practice_prompts(
                        title=safe_title,
                        course_title=course_title,
                        world_metaphor=world_metaphor,
                        question_style=question_style,
                        key_phrases=[
                            f"Integra los conceptos principales de {safe_title}",
                            f"Aplica con precision los criterios de {course_title}",
                        ],
                    )
                else:
                    clean_prompts = [
                        {
                            "id": "q1",
                            "question": f"¿Como explicarias {safe_title} y su aplicacion practica?",
                            "rubric_points": [
                                f"Define la idea principal de {safe_title}",
                                "Conecta el concepto con un caso practico del ramo",
                            ],
                            "challenge_type": "concept",
                            "language": lang_hint,
                            "starter_code": None,
                        }
                    ]

            normalized_nodes.append(
                {
                    "id": nid,
                    "parent_ids": raw_parents,
                    "branch": branch,
                    "block": safe_block,
                    "title": safe_title,
                    "summary": str(n.get("summary") or f"Conceptos clave de {course_title}"),
                    "story_script": clean_story,
                    "eval_prompts": clean_prompts,
                    "storyboard_ref": None,
                }
            )

        dedupe_warnings = _deduplicate_node_titles(normalized_nodes)
        scope_warnings = _audit_and_guard_node_scope(normalized_nodes, engine_type=engine_type)
        if warnings_out is not None:
            if dedupe_warnings:
                warnings_out.extend(dedupe_warnings)
            if scope_warnings:
                warnings_out.extend(scope_warnings)
        return (normalized_nodes, comp.provider)
    except (AiProviderError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        reason = _classify_ingest_error(exc)
        logger.warning(
            "Ingesta single-pass fallo para %s (%s) — activando fallback local",
            course_code,
            reason,
        )
        if warnings_out is not None:
            warnings_out.append(f"La generacion con IA fallo ({reason}); se uso respaldo local.")
        fallback = _fallback_nodes_from_chunks(
            course_title=course_title,
            world_metaphor=world_metaphor,
            chunks=chunks,
            explanation_style=explanation_style,
            question_style=question_style,
            engine_type=engine_type,
            default_language=default_language,
        )
        return (fallback, "local_fallback")


_generate_tree_with_ai = _generate_nodes_with_ai


def _next_unique_node_id(prefix: str, start_idx: int, used_ids: set[str]) -> str:
    idx = start_idx
    while f"{prefix}{idx}" in used_ids:
        idx += 1
    nid = f"{prefix}{idx}"
    used_ids.add(nid)
    return nid


def _fallback_batch_nodes_from_chunks(
    *,
    batch_index: int,
    course_title: str,
    world_metaphor: str,
    chunks: list[ExtractedChunk],
    used_ids: set[str],
    explanation_style: str = "narrative",
    question_style: str = "direct",
    engine_type: str = "concept_tree",
    default_language: str = "text",
) -> list[dict[str, Any]]:
    """Construye 3..4 nodos theory + 1 nodo practice para un bloque individual si la llamada IA falla."""
    segments = _group_chunks_avoiding_generic_titles(chunks)
    if not segments:
        segments = [(f"Bloque {batch_index} · {course_title}", f"Conceptos del bloque {batch_index} de {course_title}.")]

    while len(segments) < 4:
        idx = len(segments) + 1
        base_title, base_text = segments[(idx - 1) % max(1, len(segments))]
        segments.append((f"{base_title} · Parte {idx}", base_text))

    theory_segments = segments[:4] if len(segments) >= 5 else segments[:3]
    practice_seg = segments[len(theory_segments)] if len(segments) > len(theory_segments) else segments[-1]
    batch_has_code = any(
        _text_contains_code_signals(f"{c.section_title}\n{c.content}", default_language)
        for c in chunks
    )

    nodes: list[dict[str, Any]] = []
    theory_ids: list[str] = []

    for t_idx, (sec_title, text_snippet) in enumerate(theory_segments, start=1):
        nid = _next_unique_node_id(f"B{batch_index}_T", t_idx, used_ids)
        theory_ids.append(nid)
        # Formar 1..2 columnas paralelas: t_idx=1 y t_idx=3 salen desde el nucleo (parent_ids=[])
        if t_idx in (1, 3):
            parents: list[str] = []
        else:
            parents = [theory_ids[-2]]

        raw_sec = re.sub(r"^(Seccion|Pagina|Slide)\s+\d+[:\s]*", "", sec_title).strip()
        clean_title = _sanitize_title(raw_sec, f"Bloque {batch_index} · Concepto {t_idx}")
        title = _truncate_clean(clean_title, 70)
        block = f"Bloque {batch_index} · Fundamentos"

        key_phrases = [
            s.strip().rstrip(".")
            for s in re.split(r"[.;]\s+|\n+", text_snippet)
            if len(s.strip()) >= 20 and _is_valid_title(s)
        ][:3]
        while len(key_phrases) < 2:
            key_phrases.append(f"Explica el rol de {title} dentro de {course_title}")

        story_script = _build_fallback_story(
            explanation_style=explanation_style,
            title=title,
            course_title=course_title,
            world_metaphor=world_metaphor,
            text_snippet=text_snippet,
            key_phrases=key_phrases,
            engine_type=engine_type,
            default_language=default_language,
            branch="theory",
        )
        q_text = _build_fallback_question(
            question_style=question_style,
            title=title,
            course_title=course_title,
            world_metaphor=world_metaphor,
        )

        if engine_type == "language_studio":
            eval_prompts = _build_fallback_language_studio_prompts(
                branch="theory",
                title=title,
                course_title=course_title,
                key_phrases=key_phrases,
                node_index=t_idx,
            )
        elif engine_type == "math_lab":
            eval_prompts = _build_fallback_math_lab_prompts(
                branch="theory",
                title=title,
                course_title=course_title,
                key_phrases=key_phrases,
                node_index=t_idx,
            )
        elif engine_type == "code_lab" and _text_contains_code_signals(text_snippet, default_language):
            eval_prompts = _build_fallback_code_lab_prompts(
                branch="theory",
                title=title,
                course_title=course_title,
                world_metaphor=world_metaphor,
                question_style=question_style,
                key_phrases=key_phrases,
                default_language=default_language,
                node_index=t_idx,
            )
        else:
            eval_prompts = [
                {
                    "id": "q1",
                    "question": q_text,
                    "rubric_points": [p[:160] for p in key_phrases[:3]],
                    "challenge_type": "concept",
                    "language": default_language if engine_type == "code_lab" else "text",
                    "starter_code": None,
                },
                {
                    "id": "q2",
                    "question": f"¿Que fallo o consecuencia ocurre en {course_title} si se aplica mal {title}?",
                    "rubric_points": [
                        f"Identifica errores comunes y consecuencias practicas en {title}",
                        key_phrases[0][:160],
                    ],
                    "challenge_type": "concept",
                    "language": default_language if engine_type == "code_lab" else "text",
                    "starter_code": None,
                },
            ]

        nodes.append(
            {
                "id": nid,
                "parent_ids": parents,
                "branch": "theory",
                "block": block,
                "title": title,
                "summary": f"Comprension aplicada de {title} en el bloque {batch_index} de {course_title}.",
                "story_script": story_script,
                "eval_prompts": eval_prompts,
                "storyboard_ref": None,
            }
        )

    # 1 nodo practice integrador del bloque con 6 ejercicios
    p_sec_title, p_snippet = practice_seg
    raw_p_sec = re.sub(r"^(Seccion|Pagina|Slide)\s+\d+[:\s]*", "", p_sec_title).strip()
    clean_p_title = _sanitize_title(raw_p_sec, f"Integracion Bloque {batch_index}")
    p_title = (
        f"Taller Oral Bloque {batch_index} · Integracion"
        if engine_type == "language_studio"
        else f"Taller Practico Bloque {batch_index}: {_truncate_clean(clean_p_title, 46)}"
    )
    p_id = _next_unique_node_id(f"B{batch_index}_P", 1, used_ids)
    p_key_phrases = [
        s.strip().rstrip(".")
        for s in re.split(r"[.;]\s+|\n+", p_snippet)
        if len(s.strip()) >= 20 and _is_valid_title(s)
    ][:3]
    while len(p_key_phrases) < 2:
        p_key_phrases.append(f"Integra los conceptos del bloque {batch_index} en {course_title}")

    p_story = _build_fallback_story(
        explanation_style=explanation_style,
        title=p_title,
        course_title=course_title,
        world_metaphor=world_metaphor,
        text_snippet=p_snippet,
        key_phrases=p_key_phrases,
        engine_type=engine_type,
        default_language=default_language,
        branch="practice",
    )
    if engine_type == "language_studio":
        p_prompts = _build_fallback_language_studio_prompts(
            branch="practice",
            title=p_title,
            course_title=course_title,
            key_phrases=p_key_phrases,
            node_index=batch_index,
        )
    elif engine_type == "math_lab":
        p_prompts = _build_fallback_math_lab_prompts(
            branch="practice",
            title=p_title,
            course_title=course_title,
            key_phrases=p_key_phrases,
            node_index=batch_index,
        )
    elif engine_type == "code_lab" and batch_has_code:
        p_prompts = _build_fallback_code_lab_prompts(
            branch="practice",
            title=p_title,
            course_title=course_title,
            world_metaphor=world_metaphor,
            question_style=question_style,
            key_phrases=p_key_phrases,
            default_language=default_language,
            node_index=batch_index,
        )
    else:
        p_prompts = _build_fallback_concept_practice_prompts(
            title=p_title,
            course_title=course_title,
            world_metaphor=world_metaphor,
            question_style=question_style,
            key_phrases=p_key_phrases,
        )

    nodes.append(
        {
            "id": p_id,
            "parent_ids": list(theory_ids[:3]),
            "branch": "practice",
            "block": f"Bloque {batch_index} · Practica Integradora",
            "title": p_title,
            "summary": f"Taller integrador del bloque {batch_index} en {course_title}.",
            "story_script": p_story,
            "eval_prompts": p_prompts,
            "storyboard_ref": None,
        }
    )
    return nodes


def _generate_multipass_nodes_with_ai(
    *,
    course_code: str,
    course_title: str,
    world_metaphor: str,
    batches: list[list[ExtractedChunk]],
    preferred_provider: str = "auto",
    explanation_style: str = "narrative",
    question_style: str = "direct",
    engine_type: str = "concept_tree",
    default_language: str = "text",
) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    """Ingesta Multi-Pasada (Map-Reduce por bloques): sintetiza 2..6 lotes y ensambla un DAG de hasta 28 nodos."""
    total_batches = len(batches)
    exp_rule = explanation_style_instruction(explanation_style, world_metaphor)
    q_rule = question_style_instruction(question_style, world_metaphor)
    if engine_type == "language_studio":
        engine_extra = _language_studio_architect_rules()
        lang_hint = "en"
    elif engine_type == "math_lab":
        engine_extra = _math_lab_architect_rules(default_language)
        lang_hint = default_language if default_language in _CODE_LANGUAGES else "text"
    elif engine_type == "code_lab":
        engine_extra = _code_lab_architect_rules(default_language)
        lang_hint = default_language
    else:
        engine_extra = ""
        lang_hint = "text"

    if engine_type == "language_studio":
        prompt_examples_json = (
            '        {"id": "q1", "question": "Ordena los bloques en ingles y descarta distractores.", "rubric_points": ["...", "..."], "challenge_type": "word_order", "language": "en", "starter_code": null, "interaction_data": {"tiles": ["She", "goes", "to", "university", "every", "morning"], "distractors": ["go", "does"], "hint_es": "3a persona singular en Present Simple"}},\n'
            '        {"id": "q2", "question": "Detecta y corrige el error tipico de hispanohablante.", "rubric_points": ["...", "..."], "challenge_type": "find_error", "language": "en", "starter_code": null, "interaction_data": {"sentence": "She don\'t study English on Mondays.", "tokens": ["She", "don\'t", "study", "English", "on", "Mondays."], "allow_no_error": true, "error_token": "don\'t", "correction": "doesn\'t"}}\n'
        )
    elif engine_type == "math_lab":
        prompt_examples_json = (
            '        {"id": "q1", "question": "Calcula el valor numerico de $VAN$ para una inversion de $100.000 y flujo de $121.000 a $r=10\\\\%$ en 2 periodos.", "rubric_points": ["Plantea correctamente la formula", "Obtiene el valor numerico exacto"], "challenge_type": "numeric_solve", "language": "text", "starter_code": null, "interaction_data": {"expected_value": 0, "tolerance_rel": 0.02, "tolerance_abs": 0.01, "unit": "CLP", "requires_steps": true}},\n'
            '        {"id": "q2", "question": "Detecta el paso con error en la resolucion del valor presente y corrigelo.", "rubric_points": ["Identifica el Paso 2", "Divide por $(1+r)$ en vez de multiplicar"], "challenge_type": "math_error", "language": "text", "starter_code": null, "interaction_data": {"steps": ["Paso 1: $VP = \\\\frac{110.000}{1+0.10}$", "Paso 2: $VP = 110.000 \\\\times 1.10$", "Paso 3: $VP = 121.000$"], "error_step_index": 1, "correction_latex": "VP = \\\\frac{110.000}{1.10} = 100.000", "allow_no_error": true}},\n'
            '        {"id": "q3", "question": "Deriva paso a paso la expresion general de $f\'(x)$ para $f(x) = 3x^2 + 2x$.", "rubric_points": ["Aplica regla de la potencia", "Obtiene $f\'(x) = 6x + 2$"], "challenge_type": "step_derivation", "language": "text", "starter_code": null, "interaction_data": {"expected_latex": "f\'(x) = 6x + 2", "variables": ["x"]}}\n'
        )
    else:
        prompt_examples_json = (
            f'        {{"id": "q1", "question": "...", "rubric_points": ["...", "..."], "challenge_type": "concept", "language": "{lang_hint}", "starter_code": null}},\n'
            f'        {{"id": "q2", "question": "...", "rubric_points": ["...", "..."], "challenge_type": "debug", "language": "{lang_hint}", "starter_code": "..."}}\n'
        )

    all_nodes: list[dict[str, Any]] = []
    global_used_ids: set[str] = set()
    block_root_ids: set[str] = set()
    prior_index: list[dict[str, str]] = []
    ai_providers_used: list[str] = []
    fallback_batches: list[int] = []
    warnings: list[str] = []

    total_chunks_acc = 0
    sampled_chunks_acc = 0
    total_chars_acc = 0
    sampled_chars_acc = 0

    for b_idx, batch_chunks in enumerate(batches, start=1):
        batch_digest, batch_stats = _sample_chunks_with_stats(
            batch_chunks,
            max_chunks=65,
            max_chars=36000,
        )
        total_chunks_acc += int(batch_stats["total_chunks"])
        sampled_chunks_acc += int(batch_stats["sampled_chunks"])
        total_chars_acc += int(batch_stats["total_chars"])
        sampled_chars_acc += int(batch_stats["sampled_chars"])

        batch_files = sorted({c.source_file for c in batch_chunks}, key=_natural_sort_key)

        system_prompt = (
            f"Eres el Arquitecto Pedagogico de Brotal en MODO MULTI-PASADA (Bloque {b_idx} de {total_batches}).\n"
            f"Convierte los apuntes de ESTE BLOQUE en un sub-arbol JSON profundo de 4 a 6 nodos:\n"
            f"- COPA (`branch: \"theory\"`, Lecciones): genera ENTRE 3 Y 5 NODOS `theory` formando 1 a 2 columnas "
            f"paralelas propias de este bloque. El primer nodo `theory` del bloque DEBE llevar `parent_ids: []` "
            f"para salir directo desde el nucleo central del ramo y mantener el arbol ancho (NUNCA una torre vertical "
            f"de 1 sola columna). Usa IDs prefijados unicos: `B{b_idx}_T1`, `B{b_idx}_T2`, etc.\n"
            f"- RAIZ (`branch: \"practice\"`, Taller integrador): genera 1 NODO `practice` (`B{b_idx}_P1`) conectado "
            f"en `parent_ids` a los nodos `theory` de ESTE bloque.\n"
            "REGLAS OBLIGATORIAS:\n"
            f"1. SEPARACION ESTRICTA `theory` vs `practice`:\n"
            f"   - En `theory`: `story_script` completo siguiendo esta preferencia: {exp_rule} "
            "Marca 3 a 6 conceptos clave con `**negrita**` e incluye 2 a 3 `eval_prompts` estrictamente sobre ese tema.\n"
            "   - En `practice`: PROHIBIDO escribir clase teorica larga en `story_script`; guarda UNICAMENTE un briefing "
            "corto y accionable de 2 a 4 lineas y genera **6 a 8 `eval_prompts` variados e integradores**.\n"
            "2. CONTRATO ESTRICTO EXPLICACION <-> PREGUNTAS Y AISLAMIENTO POR BLOQUE: todo lo evaluado en `eval_prompts` "
            "debe estar explicado en el `story_script` de ESTE nodo; en `practice`, cada pregunta SOLO puede evaluar conceptos, "
            "formulas o funciones efectivamente explicados en el `story_script` de sus `parent_ids` de ESTE MISMO bloque "
            "(PROHIBIDO copiar preguntas globales del archivo fuente que pertenezcan a secciones de otro bloque o a temas omitidos).\n"
            "   - PROHIBIDO mencionar jerga interna del prompt, etiquetas en ingles de plantilla o nombres de campos (`rubric`, `story_script`, `interaction_data`, "
            "`challenge_type`) en texto visible al estudiante.\n"
            "   - Para matematica usa EXCLUSIVAMENTE `$...$` y `$$...$$` (PROHIBIDO `\\(...\\)` y `\\[...\\]`) y NUNCA pongas "
            "comandos LaTeX (`\\ln`, `\\frac`, `\\sum`, `\\log_2`, `\\bar`) dentro de backticks `` `...` ``.\n"
            "3. NO dupliques temas ni titulos (ni en `theory` ni en `practice`) ya cubiertos en bloques previos (revisa el indice de bloques anteriores).\n"
            "4. Ningun titulo puede ser una linea separadora ni repetir subtitulos genericos crudos.\n"
            f"5. Estilo de preguntas: {q_rule} Cada pregunta lleva 2 a 3 `rubric_points` verificables.\n"
            f"{engine_extra}"
            "Responde UNICAMENTE JSON valido con la clave `nodes`:\n"
            "{\n"
            '  "nodes": [\n'
            "    {\n"
            f'      "id": "B{b_idx}_T1",\n'
            '      "parent_ids": [],\n'
            '      "branch": "theory",\n'
            f'      "block": "Bloque {b_idx} · ...",\n'
            '      "title": "...",\n'
            '      "summary": "...",\n'
            '      "story_script": "Parrafo 1...\\n\\nParrafo 2...",\n'
            '      "eval_prompts": [\n'
            f"{prompt_examples_json}"
            "      ]\n"
            "    }\n"
            "  ]\n"
            "}"
        )

        prior_section = (
            f"Indice compacto de bloques previos (NO repitas estos temas):\n{json.dumps(prior_index, ensure_ascii=False)}\n\n"
            if prior_index
            else ""
        )
        user_prompt = (
            f"Codigo: {course_code}\n"
            f"Ramo: {course_title}\n"
            f"Bloque actual: {b_idx} de {total_batches}\n"
            f"Motor de estudio: {engine_type} (lenguaje: {lang_hint})\n"
            f"Estilo de explicacion: {explanation_style}\n"
            f"Estilo de preguntas: {question_style}\n"
            f"Metafora del mundo: {world_metaphor}\n"
            f"Archivos en este bloque ({len(batch_files)}): {', '.join(batch_files)}\n\n"
            f"{prior_section}"
            f"Apuntes del bloque {b_idx}:\n{batch_digest}"
        )

        def _is_retryable_batch_exc(exc_obj: Exception) -> bool:
            if isinstance(exc_obj, json.JSONDecodeError):
                return True
            if isinstance(exc_obj, AiProviderError):
                low_e = str(exc_obj).lower()
                if any(
                    tok in low_e
                    for tok in (
                        "429",
                        "rate limit",
                        "too many requests",
                        "quota",
                        "401",
                        "403",
                        "api key",
                        "ningun proveedor",
                        "unauthorized",
                    )
                ):
                    return False
                return any(
                    tok in low_e
                    for tok in ("timeout", "timed out", "502", "503", "504", "connection", "temporar", "reset", "eof")
                )
            return False

        try:
            comp = None
            parsed = None
            raw_nodes = None
            for attempt_idx in range(2):
                try:
                    attempt_messages = [
                        {"role": "system", "content": system_prompt},
                        {
                            "role": "user",
                            "content": (
                                user_prompt
                                if attempt_idx == 0
                                else (
                                    f"{user_prompt}\n\nIMPORTANTE: El intento anterior devolvio JSON invalido. "
                                    "Responde UNICAMENTE JSON estricto y completo escapando barras LaTeX como `\\\\`."
                                )
                            ),
                        },
                    ]
                    comp = ai_router.complete_chat(
                        attempt_messages,
                        preferred_provider=preferred_provider,
                        json_mode=True,
                        temperature=0.35 if attempt_idx == 0 else 0.2,
                        max_tokens=6144,
                        timeout=90.0,
                        allow_small_fallback=False,
                    )
                    parsed = extract_json_object(comp.text)
                    raw_nodes = parsed.get("nodes")
                    if not isinstance(raw_nodes, list) or len(raw_nodes) < 2:
                        raise ValueError(f"El LLM devolvio menos de 2 nodos para el bloque {b_idx}")
                    break
                except (AiProviderError, ValueError, KeyError, TypeError, json.JSONDecodeError) as retry_exc:
                    if attempt_idx == 0 and _is_retryable_batch_exc(retry_exc):
                        logger.warning(
                            "Ingesta multi-pasada %s — Lote %d/%d fallo transitoriamente (%s); reintentando 1 vez.",
                            course_code,
                            b_idx,
                            total_batches,
                            _classify_ingest_error(retry_exc),
                        )
                        continue
                    raise
            assert comp is not None and isinstance(raw_nodes, list)

            capped_raw = raw_nodes[:6]
            raw_to_assigned: dict[str, str] = {}
            assigned_ids: list[str] = []

            for n_idx, n in enumerate(capped_raw, start=1):
                branch_hint = "practice" if str(n.get("branch")).lower() == "practice" else "theory"
                raw_id = str(n.get("id") or "").strip()
                prefix = f"B{b_idx}_"
                candidate = raw_id if raw_id.startswith(prefix) else (f"{prefix}{raw_id}" if raw_id else "")
                if not candidate or candidate in global_used_ids:
                    tag = "P" if branch_hint == "practice" else "T"
                    nid = _next_unique_node_id(f"B{b_idx}_{tag}", n_idx, global_used_ids)
                else:
                    nid = candidate
                    global_used_ids.add(nid)
                assigned_ids.append(nid)
                if raw_id:
                    raw_to_assigned[raw_id] = nid
                raw_to_assigned[nid] = nid

            batch_valid_ids = set(assigned_ids)
            batch_nodes: list[dict[str, Any]] = []
            batch_theory_ids: list[str] = []
            first_theory_seen = False

            for n_idx, (n, nid) in enumerate(zip(capped_raw, assigned_ids, strict=True)):
                branch = "practice" if str(n.get("branch")).lower() == "practice" else "theory"
                if n_idx == 0:
                    branch = "theory"

                mapped_parents: list[str] = []
                for p in n.get("parent_ids") or []:
                    p_str = str(p).strip()
                    resolved = raw_to_assigned.get(p_str, p_str)
                    if resolved in batch_valid_ids and resolved != nid and resolved not in mapped_parents:
                        mapped_parents.append(resolved)

                if branch == "theory":
                    if not first_theory_seen:
                        mapped_parents = []
                        first_theory_seen = True
                        block_root_ids.add(nid)
                    batch_theory_ids.append(nid)
                else:
                    if not mapped_parents and batch_theory_ids:
                        mapped_parents = list(batch_theory_ids[:3])

                safe_title = _sanitize_title(
                    str(n.get("title") or ""),
                    f"Bloque {b_idx} · Nodo {n_idx + 1}",
                )
                safe_block = _sanitize_title(
                    str(n.get("block") or ""),
                    f"Bloque {b_idx} · Practica" if branch == "practice" else f"Bloque {b_idx} · Fundamentos",
                )

                raw_prompts = n.get("eval_prompts") or []
                prompt_cap = 10 if branch == "practice" else 5
                clean_prompts = [
                    _normalize_prompt_item(
                        p,
                        p_idx=p_idx,
                        node_title=safe_title,
                        nid=nid,
                        engine_type=engine_type,
                        default_language=default_language,
                    )
                    for p_idx, p in enumerate(raw_prompts[:prompt_cap], start=1)
                    if isinstance(p, dict)
                ]
                clean_prompts = finalize_eval_prompts(clean_prompts)

                if engine_type == "language_studio":
                    has_lang_challenge = any(
                        cp.get("challenge_type") in LANGUAGE_CHALLENGE_TYPES
                        for cp in clean_prompts
                    )
                    if not has_lang_challenge:
                        clean_prompts = _build_fallback_language_studio_prompts(
                            branch=branch,
                            title=safe_title,
                            course_title=course_title,
                            key_phrases=[
                                f"Aplica con precision las reglas gramaticales y vocabulario de {safe_title}",
                                "Respeta estructuras afirmativa, negativa e interrogativa en ingles",
                            ],
                            node_index=n_idx + 1,
                        )

                if not clean_prompts:
                    if engine_type == "math_lab":
                        clean_prompts = _build_fallback_math_lab_prompts(
                            branch=branch,
                            title=safe_title,
                            course_title=course_title,
                            key_phrases=[
                                f"Plantea y resuelve cuantitativamente los conceptos de {safe_title}",
                                f"Verifica supuestos, signos y unidades del bloque {b_idx} en {course_title}",
                            ],
                            node_index=n_idx + 1,
                        )
                    elif branch == "practice":
                        clean_prompts = _build_fallback_concept_practice_prompts(
                            title=safe_title,
                            course_title=course_title,
                            world_metaphor=world_metaphor,
                            question_style=question_style,
                            key_phrases=[
                                f"Integra los conceptos principales de {safe_title}",
                                f"Aplica los criterios tecnicos del bloque {b_idx} en {course_title}",
                            ],
                        )
                    else:
                        clean_prompts = [
                            {
                                "id": "q1",
                                "question": f"¿Como explicarias {safe_title} y su aplicacion practica?",
                                "rubric_points": [
                                    f"Define la idea principal de {safe_title}",
                                    "Conecta el concepto con un caso practico del ramo",
                                ],
                                "challenge_type": "concept",
                                "language": lang_hint,
                                "starter_code": None,
                            }
                        ]

                batch_nodes.append(
                    {
                        "id": nid,
                        "parent_ids": mapped_parents,
                        "branch": branch,
                        "block": safe_block,
                        "title": safe_title,
                        "summary": str(n.get("summary") or f"Conceptos clave del bloque {b_idx} en {course_title}"),
                        "story_script": _strip_bullet_lists(str(n.get("story_script") or "")),
                        "eval_prompts": clean_prompts,
                        "storyboard_ref": None,
                    }
                )

            all_nodes.extend(batch_nodes)
            ai_providers_used.append(comp.provider)
            for bn in batch_nodes:
                prior_index.append(
                    {"id": str(bn["id"]), "title": str(bn["title"]), "block": str(bn["block"])}
                )

        except (AiProviderError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            reason = _classify_ingest_error(exc)
            fallback_batches.append(b_idx)
            warn_msg = f"Lote {b_idx}/{total_batches} cayó a respaldo local ({reason})."
            warnings.append(warn_msg)
            logger.warning(
                "Ingesta multi-pasada %s — %s",
                course_code,
                warn_msg,
            )
            fb_nodes = _fallback_batch_nodes_from_chunks(
                batch_index=b_idx,
                course_title=course_title,
                world_metaphor=world_metaphor,
                chunks=batch_chunks,
                used_ids=global_used_ids,
                explanation_style=explanation_style,
                question_style=question_style,
                engine_type=engine_type,
                default_language=default_language,
            )
            if fb_nodes:
                first_fb_theory = next((x for x in fb_nodes if x["branch"] == "theory"), None)
                if first_fb_theory is not None:
                    first_fb_theory["parent_ids"] = []
                    block_root_ids.add(str(first_fb_theory["id"]))
            all_nodes.extend(fb_nodes)
            for bn in fb_nodes:
                prior_index.append(
                    {"id": str(bn["id"]), "title": str(bn["title"]), "block": str(bn["block"])}
                )

    # Fase Reduce / Ensamblado del DAG: cap global de 28 nodos, IDs 100% unicos y parent_ids validos sin cruzar bloques
    assembled = all_nodes[:28]
    final_valid_ids = {str(n["id"]) for n in assembled}
    theory_ids_by_block: dict[str, list[str]] = {}
    for n in assembled:
        if n.get("branch") == "theory":
            bk = _node_block_key(n)
            theory_ids_by_block.setdefault(bk, []).append(str(n["id"]))

    for node in assembled:
        nid = str(node["id"])
        if nid in block_root_ids:
            node["parent_ids"] = []
            continue
        cleaned_parents: list[str] = []
        for p in node.get("parent_ids") or []:
            p_str = str(p)
            if p_str in final_valid_ids and p_str != nid and p_str not in cleaned_parents:
                cleaned_parents.append(p_str)
        if node.get("branch") == "practice" and not cleaned_parents:
            same_block_theories = [
                tid for tid in theory_ids_by_block.get(_node_block_key(node), []) if tid != nid
            ]
            if same_block_theories:
                cleaned_parents = same_block_theories[:3]
        node["parent_ids"] = cleaned_parents

    dedupe_warnings = _deduplicate_node_titles(assembled)
    warnings.extend(dedupe_warnings)
    scope_warnings = _audit_and_guard_node_scope(assembled, engine_type=engine_type)
    warnings.extend(scope_warnings)

    if fallback_batches and not ai_providers_used:
        logger.error(
            "Ingesta multi-pasada %s: todos los bloques (%d/%d) cayeron a respaldo local",
            course_code,
            len(fallback_batches),
            total_batches,
        )

    coverage_pct = min(100, round(sampled_chars_acc * 100 / max(1, total_chars_acc)))
    coverage_warning: str | None = None
    if coverage_pct < 85:
        coverage_warning = (
            f"Todo el texto ({total_chunks_acc} secciones) quedó indexado en el buscador y Chat Tutor, "
            f"pero el árbol se sintetizó desde una muestra del {coverage_pct}% del material "
            f"en {total_batches} bloques. Para máxima profundidad por unidad, divide el material "
            "extenso en tandas usando Agregar al árbol."
        )

    if not ai_providers_used:
        provider_used = "local_fallback"
    elif not fallback_batches:
        provider_used = ai_providers_used[0]
    else:
        provider_used = "partial_fallback"

    coverage_stats = {
        "total_chunks": total_chunks_acc,
        "sampled_chunks": sampled_chunks_acc,
        "total_chars": total_chars_acc,
        "sampled_chars": sampled_chars_acc,
        "coverage_pct": coverage_pct,
        "coverage_warning": coverage_warning,
        "fallback_used": bool(fallback_batches),
        "fallback_batches": fallback_batches,
        "warnings": warnings,
    }
    return (assembled, provider_used, coverage_stats)


def _fallback_append_nodes_from_chunks(
    *,
    course_title: str,
    world_metaphor: str,
    chunks: list[ExtractedChunk],
    existing_nodes: list[dict[str, Any]],
    explanation_style: str = "narrative",
    question_style: str = "direct",
    engine_type: str = "concept_tree",
    default_language: str = "text",
) -> list[dict[str, Any]]:
    """Construye de 2 a 4 nodos nuevos conectados al arbol existente cuando no hay IA externa."""
    existing_ids = {str(n["id"]) for n in existing_nodes}
    used_ids = set(existing_ids)

    theory_anchors = [str(n["id"]) for n in existing_nodes if n.get("branch") == "theory"]
    anchor_id = theory_anchors[-1] if theory_anchors else str(existing_nodes[-1]["id"])

    segments = _group_chunks_avoiding_generic_titles(chunks)
    if not segments:
        segments = [(course_title, f"Conceptos incrementales de {course_title}.")]

    while len(segments) < 2:
        idx = len(segments) + 1
        base_title, base_text = segments[(idx - 1) % max(1, len(segments))]
        segments.append((f"{base_title} · Aplicacion {idx}", base_text))

    selected = segments[:4]
    theory_count = max(1, len(selected) - 1)
    course_has_code = any(
        _text_contains_code_signals(f"{c.section_title}\n{c.content}", default_language)
        for c in chunks
    )
    nodes: list[dict[str, Any]] = []
    prev_theory_id = anchor_id

    for i, (sec_title, text_snippet) in enumerate(selected, start=1):
        is_theory = i <= theory_count
        branch = "theory" if is_theory else "practice"
        nid = _next_unique_node_id("A", i, used_ids)
        if is_theory:
            parents = [prev_theory_id]
            prev_theory_id = nid
        else:
            parents = [prev_theory_id]

        block = "Bloque Incremental · Teoria" if is_theory else "Bloque Incremental · Practica"
        raw_sec = re.sub(r"^(Seccion|Pagina|Slide)\s+\d+[:\s]*", "", sec_title).strip()
        clean_title = _sanitize_title(raw_sec, f"Tema Incremental {i}")
        title = (
            _truncate_clean(clean_title, 70)
            if is_theory
            else f"Taller Practico: {_truncate_clean(clean_title, 58)}"
        )

        key_phrases = [
            s.strip().rstrip(".")
            for s in re.split(r"[.;]\s+|\n+", text_snippet)
            if len(s.strip()) >= 20 and _is_valid_title(s)
        ][:3]
        while len(key_phrases) < 2:
            key_phrases.append(f"Explica el rol de {title} dentro de {course_title}")

        story_script = _build_fallback_story(
            explanation_style=explanation_style,
            title=title,
            course_title=course_title,
            world_metaphor=world_metaphor,
            text_snippet=text_snippet,
            key_phrases=key_phrases,
            engine_type=engine_type,
            default_language=default_language,
            branch=branch,
        )
        q_text = _build_fallback_question(
            question_style=question_style,
            title=title,
            course_title=course_title,
            world_metaphor=world_metaphor,
        )

        if engine_type == "language_studio":
            eval_prompts = _build_fallback_language_studio_prompts(
                branch=branch,
                title=title,
                course_title=course_title,
                key_phrases=key_phrases,
                node_index=i,
            )
        elif engine_type == "math_lab":
            eval_prompts = _build_fallback_math_lab_prompts(
                branch=branch,
                title=title,
                course_title=course_title,
                key_phrases=key_phrases,
                node_index=i,
            )
        elif engine_type == "code_lab" and (
            _text_contains_code_signals(text_snippet, default_language)
            if branch == "theory"
            else course_has_code
        ):
            eval_prompts = _build_fallback_code_lab_prompts(
                branch=branch,
                title=title,
                course_title=course_title,
                world_metaphor=world_metaphor,
                question_style=question_style,
                key_phrases=key_phrases,
                default_language=default_language,
                node_index=i,
            )
        elif branch == "practice":
            eval_prompts = _build_fallback_concept_practice_prompts(
                title=title,
                course_title=course_title,
                world_metaphor=world_metaphor,
                question_style=question_style,
                key_phrases=key_phrases,
            )
        else:
            eval_prompts = [
                {
                    "id": "q1",
                    "question": q_text,
                    "rubric_points": [p[:160] for p in key_phrases[:3]],
                    "challenge_type": "concept",
                    "language": default_language if engine_type == "code_lab" else "text",
                    "starter_code": None,
                }
            ]

        nodes.append(
            {
                "id": nid,
                "parent_ids": parents,
                "branch": branch,
                "block": block,
                "title": title,
                "summary": f"Extension incremental sobre {title} en {course_title}.",
                "story_script": story_script,
                "eval_prompts": eval_prompts,
                "storyboard_ref": None,
            }
        )

    return nodes


def _generate_append_nodes_with_ai(
    *,
    course_code: str,
    course_title: str,
    world_metaphor: str,
    chunks: list[ExtractedChunk],
    existing_nodes: list[dict[str, Any]],
    preferred_provider: str = "auto",
    explanation_style: str = "narrative",
    question_style: str = "direct",
    engine_type: str = "concept_tree",
    default_language: str = "text",
    digest_text: str | None = None,
    existing_node_stories: dict[str, str] | None = None,
    warnings_out: list[str] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Genera entre 2 y 6 nodos nuevos conectados al arbol existente sin tocar los nodos previos."""
    if digest_text is None:
        digest_text = _sample_chunks_balanced(chunks)
    files_list = sorted({c.source_file for c in chunks})
    existing_ids = {str(n["id"]) for n in existing_nodes}
    theory_anchors = [str(n["id"]) for n in existing_nodes if n.get("branch") == "theory"]
    anchor_id = theory_anchors[-1] if theory_anchors else str(existing_nodes[-1]["id"])
    exp_rule = explanation_style_instruction(explanation_style, world_metaphor)
    q_rule = question_style_instruction(question_style, world_metaphor)
    if engine_type == "language_studio":
        engine_extra = _language_studio_architect_rules()
    elif engine_type == "math_lab":
        engine_extra = _math_lab_architect_rules(default_language)
    elif engine_type == "code_lab":
        engine_extra = _code_lab_architect_rules(default_language)
    else:
        engine_extra = ""

    system_prompt = (
        "Eres el Arquitecto Pedagogico de Brotal en MODO INCREMENTAL (`append`).\n"
        "El estudiante ya tiene un Arbol de Habilidades activo con progreso guardado y acaba de subir material nuevo.\n"
        "Debes generar UNICAMENTE LOS NODOS NUEVOS (ENTRE 2 Y 6 NODOS, `theory` y/o `practice`) que cubren los archivos nuevos:\n"
        "REGLAS OBLIGATORIAS:\n"
        "1. NO repitas ni devuelvas los nodos existentes; devuelve SOLO los 2 a 6 nodos nuevos.\n"
        "2. Cada nodo nuevo DEBE tener un `id` unico que NO colisione con ningun `id` existente (ej. 'A1', 'A2', 'P_NEW1').\n"
        "3. `parent_ids` de cada nodo nuevo DEBE conectarse al menos a un nodo existente del arbol (o a otro nodo nuevo recien creado) "
        "para que quede integrado en el DAG.\n"
        f"4. SEPARACION ESTRICTA `theory` vs `practice`:\n"
        f"   - En `branch: \"theory\"` (Leccion): `story_script` completo siguiendo esta preferencia: {exp_rule} "
        "Incluye 2 a 3 `eval_prompts` estrictamente sobre ese concepto.\n"
        "   - En `branch: \"practice\"` (Taller / Simulacro): PROHIBIDO escribir una clase teorica larga en `story_script`; "
        "guarda UNICAMENTE un briefing corto y accionable de 2 a 4 lineas (objetivo, escenario y que integra de sus `parent_ids`) "
        "y genera **6 a 8 `eval_prompts` variados e integradores** mezclando los conceptos de sus `parent_ids`.\n"
        "5. DESTACADOS VISUALES EN `story_script`: En `theory`, marca entre 3 y 6 conceptos, reglas o palabras clave con `**negrita**`.\n"
        "6. CONTRATO ESTRICTO DE COBERTURA EXPLICACION <-> PREGUNTAS: En `theory`, el `story_script` DEBE explicar explicitamente "
        "todos los conceptos, sintaxis, anotaciones y `rubric_points` evaluados en `eval_prompts` de ese nodo. "
        "En `practice`, cada pregunta SOLO puede evaluar conceptos, formulas o funciones efectivamente explicados en el "
        "`story_script` de sus `parent_ids` de ESE MISMO bloque (PROHIBIDO copiar preguntas globales del archivo fuente "
        "que pertenezcan a secciones de otro bloque o a temas omitidos).\n"
        "   - PROHIBIDO mencionar jerga interna del prompt, etiquetas en ingles de plantilla o nombres de campos (`rubric`, `story_script`, `interaction_data`, "
        "`challenge_type`) en texto visible al estudiante.\n"
        "   - Para matematica usa EXCLUSIVAMENTE `$...$` y `$$...$$` (PROHIBIDO `\\(...\\)` y `\\[...\\]`) y NUNCA pongas "
        "comandos LaTeX (`\\ln`, `\\frac`, `\\sum`, `\\log_2`, `\\bar`) dentro de backticks `` `...` ``.\n"
        f"7. Estilo de preguntas: {q_rule} Cada pregunta lleva 2 a 3 `rubric_points` verificables "
        "(2 a 3 en `theory`, 6 a 8 en `practice`).\n"
        f"{engine_extra}"
        "Responde UNICAMENTE JSON valido con la clave `nodes`."
    )
    user_prompt = (
        f"Codigo: {course_code}\n"
        f"Ramo: {course_title}\n"
        f"Motor de estudio: {engine_type} (lenguaje: {default_language})\n"
        f"Metafora del mundo: {world_metaphor}\n"
        f"Nodos existentes en el arbol (NO los repitas, usalos para conectar `parent_ids`):\n"
        f"{json.dumps(existing_nodes, ensure_ascii=False)}\n\n"
        f"Archivos nuevos subidos ({len(files_list)}): {', '.join(files_list)}\n\n"
        f"Apuntes de los archivos nuevos:\n{digest_text}"
    )

    try:
        comp = ai_router.complete_chat(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            preferred_provider=preferred_provider,
            json_mode=True,
            temperature=0.35,
            max_tokens=8192,
            timeout=90.0,
            allow_small_fallback=False,
        )
        parsed = extract_json_object(comp.text)
        raw_nodes = parsed.get("nodes")
        if not isinstance(raw_nodes, list) or len(raw_nodes) < 2:
            raise ValueError("El LLM devolvio menos de 2 nodos incrementales")

        capped_nodes = raw_nodes[:6]
        used_ids = set(existing_ids)
        assigned_ids: list[str] = []
        raw_to_assigned: dict[str, str] = {}

        for idx, n in enumerate(capped_nodes, start=1):
            candidate = str(n.get("id") or "").strip()
            if not candidate or candidate in used_ids:
                nid = _next_unique_node_id("A", idx, used_ids)
            else:
                nid = candidate
                used_ids.add(nid)
            assigned_ids.append(nid)
            if candidate:
                raw_to_assigned[candidate] = nid

        valid_parent_universe = existing_ids | set(assigned_ids)
        normalized_nodes: list[dict[str, Any]] = []

        for idx, (n, nid) in enumerate(zip(capped_nodes, assigned_ids, strict=True)):
            mapped_parents: list[str] = []
            for p in n.get("parent_ids") or []:
                p_str = str(p).strip()
                resolved_p = raw_to_assigned.get(p_str, p_str)
                if resolved_p in valid_parent_universe and resolved_p != nid and resolved_p not in mapped_parents:
                    mapped_parents.append(resolved_p)

            if not mapped_parents:
                mapped_parents = [anchor_id if idx == 0 else assigned_ids[idx - 1]]

            branch = "practice" if str(n.get("branch")).lower() == "practice" else "theory"
            safe_title = _sanitize_title(str(n.get("title") or ""), f"Tema Nuevo {idx + 1} · {course_title}")
            safe_block = _sanitize_title(
                str(n.get("block") or ""),
                "Bloque Practico Incremental" if branch == "practice" else "Bloque Conceptual Incremental",
            )

            raw_prompts = n.get("eval_prompts") or []
            prompt_cap = 10 if branch == "practice" else 5
            clean_prompts = [
                _normalize_prompt_item(
                    p,
                    p_idx=p_idx,
                    node_title=safe_title,
                    nid=nid,
                    engine_type=engine_type,
                    default_language=default_language,
                )
                for p_idx, p in enumerate(raw_prompts[:prompt_cap], start=1)
                if isinstance(p, dict)
            ]
            clean_prompts = finalize_eval_prompts(clean_prompts)
            if engine_type == "language_studio":
                has_lang_challenge = any(
                    cp.get("challenge_type") in LANGUAGE_CHALLENGE_TYPES
                    for cp in clean_prompts
                )
                if not has_lang_challenge:
                    clean_prompts = _build_fallback_language_studio_prompts(
                        branch=branch,
                        title=safe_title,
                        course_title=course_title,
                        key_phrases=[
                            f"Aplica las reglas gramaticales y vocabulario de {safe_title}",
                            "Respeta el orden Sujeto + Verbo + Complemento en inglés",
                        ],
                        node_index=idx + 1,
                    )
            elif not clean_prompts:
                if engine_type == "math_lab":
                    clean_prompts = _build_fallback_math_lab_prompts(
                        branch=branch,
                        title=safe_title,
                        course_title=course_title,
                        key_phrases=[
                            f"Plantea y resuelve cuantitativamente los conceptos de {safe_title}",
                            f"Verifica supuestos, signos y unidades en {course_title}",
                        ],
                        node_index=idx + 1,
                    )
                else:
                    clean_prompts = [
                        {
                            "id": "q1",
                            "question": f"¿Como explicarias {safe_title} y su conexion con el ramo?",
                            "rubric_points": [
                                f"Define la idea principal de {safe_title}",
                                "Conecta el concepto con un caso practico del ramo",
                            ],
                            "challenge_type": "concept",
                            "language": default_language if engine_type == "code_lab" else "text",
                            "starter_code": None,
                        }
                    ]

            normalized_nodes.append(
                {
                    "id": nid,
                    "parent_ids": mapped_parents,
                    "branch": branch,
                    "block": safe_block,
                    "title": safe_title,
                    "summary": str(n.get("summary") or f"Conceptos incrementales de {course_title}"),
                    "story_script": _strip_bullet_lists(str(n.get("story_script") or "")),
                    "eval_prompts": clean_prompts,
                    "storyboard_ref": None,
                }
            )

        scope_warnings = _audit_and_guard_node_scope(
            normalized_nodes,
            engine_type=engine_type,
            existing_node_stories=existing_node_stories,
        )
        if warnings_out is not None and scope_warnings:
            warnings_out.extend(scope_warnings)
        return (normalized_nodes, comp.provider)
    except (AiProviderError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        reason = _classify_ingest_error(exc)
        logger.warning(
            "Ingesta append fallo para %s (%s) — activando fallback local",
            course_code,
            reason,
        )
        if warnings_out is not None:
            warnings_out.append(f"La generacion incremental con IA fallo ({reason}); se uso respaldo local.")
        fallback = _fallback_append_nodes_from_chunks(
            course_title=course_title,
            world_metaphor=world_metaphor,
            chunks=chunks,
            existing_nodes=existing_nodes,
            explanation_style=explanation_style,
            question_style=question_style,
            engine_type=engine_type,
            default_language=default_language,
        )
        return (fallback, "local_fallback")


def extract_all_chunks(
    files: list[tuple[str, bytes]],
) -> tuple[list[ExtractedChunk], list[dict[str, Any]], list[dict[str, str]]]:
    """Extrae chunks de 1..N archivos y devuelve `(all_chunks, processed_files, skipped_files)`."""
    if not files:
        raise ValueError("Debes subir al menos 1 archivo (.pdf, .pptx, .docx, .md o .txt).")

    all_chunks: list[ExtractedChunk] = []
    processed_files: list[dict[str, Any]] = []
    skipped_files: list[dict[str, str]] = []

    for fname, raw_bytes in files:
        try:
            file_chunks = extract_chunks_from_bytes(fname, raw_bytes)
        except ValueError as exc:
            skipped_files.append({"filename": Path(fname).name, "reason": str(exc)})
            continue
        all_chunks.extend(file_chunks)
        processed_files.append(
            {
                "filename": Path(fname).name,
                "sections": len(file_chunks),
                "chars": sum(len(c.content) for c in file_chunks),
            }
        )

    if not all_chunks:
        if len(skipped_files) == 1:
            raise ValueError(skipped_files[0]["reason"])
        names = ", ".join(s["filename"] for s in skipped_files)
        raise ValueError(f"Ninguno de los archivos contiene texto extraible ({names}).")

    return all_chunks, processed_files, skipped_files


def resolve_effective_engine_and_language(
    course_code: str,
    title: str,
    chunks: list[ExtractedChunk],
    *,
    engine_type: Literal["auto", "concept_tree", "code_lab", "language_studio", "math_lab"] = "auto",
) -> tuple[Literal["concept_tree", "code_lab", "language_studio", "math_lab"], str]:
    """Resuelve `(effective_engine, effective_lang)` combinando deteccion automatica y override."""
    clean_code = course_code.strip().upper() or "LOCAL101"
    clean_title = title.strip() or clean_code
    detected_engine, detected_lang = detect_engine_type(clean_code, clean_title, chunks)
    if engine_type == "language_studio":
        return "language_studio", "en"
    if engine_type == "math_lab":
        return "math_lab", (detected_lang if detected_lang in _CODE_LANGUAGES else "text")
    if engine_type == "code_lab":
        return "code_lab", (detected_lang if detected_lang in _CODE_LANGUAGES else "java")
    if engine_type == "concept_tree":
        return "concept_tree", "text"
    if detected_engine == "language_studio":
        return "language_studio", "en"
    if detected_engine == "math_lab":
        return "math_lab", detected_lang
    if detected_engine == "code_lab":
        return "code_lab", detected_lang
    return "concept_tree", "text"


def _emit_progress(
    progress_cb: Callable[[int, str], None] | None,
    pct: int,
    label: str,
) -> None:
    if progress_cb is not None:
        try:
            progress_cb(pct, label)
        except Exception:
            logger.debug("Progress callback failed", exc_info=True)


def ingest_local_files(
    conn: DbConnection,
    *,
    course_code: str,
    title: str,
    career_id: str | None,
    world_metaphor: str | None,
    files: list[tuple[str, bytes]],
    preferred_provider: str = "auto",
    mode: Literal["append", "replace"] = "replace",
    explanation_style: str = "narrative",
    question_style: str = "direct",
    engine_type: Literal["auto", "concept_tree", "code_lab", "language_studio", "math_lab"] = "auto",
    user_id: str = "local",
    use_artifact_cache: bool | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
    preextracted: tuple[list[ExtractedChunk], list[dict[str, Any]], list[dict[str, str]]] | None = None,
) -> dict[str, Any]:
    """Procesa 1..N archivos locales, indexa en FTS5 y reemplaza o agrega nodos al ramo ('replace' | 'append')."""
    _emit_progress(progress_cb, 15, "Extrayendo texto de los archivos...")
    if preextracted is not None:
        all_chunks, processed_files, skipped_files = preextracted
    else:
        all_chunks, processed_files, skipped_files = extract_all_chunks(files)

    clean_code = course_code.strip().upper() or "LOCAL101"
    clean_title = title.strip() or clean_code
    slug = re.sub(r"[^a-z0-9]+", "-", clean_code.lower()).strip("-") or "course"
    course_id = f"local-{slug}"

    _detected_engine, detected_lang = detect_engine_type(clean_code, clean_title, all_chunks)
    effective_engine, effective_lang = resolve_effective_engine_and_language(
        clean_code,
        clean_title,
        all_chunks,
        engine_type=engine_type,
    )
    cache_enabled = is_cloud_mode() if use_artifact_cache is None else bool(use_artifact_cache)

    existing_row = resolve_course_row(conn, clean_code, user_id=user_id) or resolve_course_row(
        conn, course_id, user_id=user_id
    )
    existing_node_rows: list[DbRowLike] = []
    if existing_row is not None:
        existing_node_rows = conn.execute(
            """
            SELECT id, title, block_label, branch, summary, story_script
            FROM course_nodes
            WHERE user_id = ? AND course_id = ?
            ORDER BY position ASC, id ASC;
            """,
            (user_id, existing_row["id"]),
        ).fetchall()

    use_large_context = bool(ai_router.configured_providers().get("gemini")) and preferred_provider in ("auto", "gemini")
    single_pass_chunks = 80 if use_large_context else 48
    single_pass_chars = 60000 if use_large_context else 36000

    if mode == "append" and existing_row is not None and len(existing_node_rows) > 0:
        digest_text, coverage_stats = _sample_chunks_with_stats(
            all_chunks,
            max_chunks=single_pass_chunks,
            max_chars=single_pass_chars,
        )
        real_course_id = str(existing_row["id"])
        existing_lang = _infer_existing_course_language(conn, existing_row, user_id=user_id)
        if engine_type == "auto":
            if existing_row["engine_type"] == "language_studio":
                effective_engine = "language_studio"
                effective_lang = "en"
            elif existing_row["engine_type"] == "math_lab":
                effective_engine = "math_lab"
                if detected_lang in _CODE_LANGUAGES:
                    effective_lang = detected_lang
                elif existing_lang in _CODE_LANGUAGES:
                    effective_lang = existing_lang
                else:
                    effective_lang = "text"
            elif existing_row["engine_type"] == "code_lab":
                effective_engine = "code_lab"
                if detected_lang in _CODE_LANGUAGES:
                    effective_lang = detected_lang
                elif existing_lang in _CODE_LANGUAGES:
                    effective_lang = existing_lang
                else:
                    effective_lang = "java"
        elif (
            effective_engine in ("code_lab", "math_lab")
            and detected_lang not in _CODE_LANGUAGES
            and existing_lang in _CODE_LANGUAGES
        ):
            effective_lang = existing_lang

        existing_metaphor = ""
        if existing_row["pack_metadata_json"]:
            try:
                meta_dict = json.loads(existing_row["pack_metadata_json"])
                if isinstance(meta_dict, dict):
                    existing_metaphor = str(meta_dict.get("world_metaphor") or "").strip()
            except json.JSONDecodeError:
                existing_metaphor = ""

        metaphor = (world_metaphor or "").strip() or existing_metaphor or f"Laboratorio central de {clean_title}"
        existing_summary = [
            {
                "id": str(r["id"]),
                "title": str(r["title"]),
                "block": str(r["block_label"] or ""),
                "branch": str(r["branch"]),
            }
            for r in existing_node_rows
        ]
        existing_node_stories = {
            str(r["id"]): "\n".join(
                [
                    str(r["title"] or ""),
                    str(r["summary"] or ""),
                    str(r["story_script"] or ""),
                ]
            )
            for r in existing_node_rows
        }
        append_warnings: list[str] = []
        _emit_progress(progress_cb, 45, "Generando nodos incrementales con IA...")
        new_nodes, provider_used = _generate_append_nodes_with_ai(
            course_code=clean_code,
            course_title=clean_title,
            world_metaphor=metaphor,
            chunks=all_chunks,
            existing_nodes=existing_summary,
            preferred_provider=preferred_provider,
            explanation_style=explanation_style,
            question_style=question_style,
            engine_type=effective_engine,
            default_language=effective_lang,
            digest_text=digest_text,
            existing_node_stories=existing_node_stories,
            warnings_out=append_warnings,
        )
        _emit_progress(progress_cb, 80, "Guardando nodos nuevos e indice de busqueda...")
        new_nodes = _normalize_nodes_latex(new_nodes)
        added_count = append_nodes_to_course(conn, real_course_id, new_nodes, user_id=user_id)
        conn.execute(
            """
            UPDATE courses
            SET engine_type = ?, dominant_language = COALESCE(dominant_language, ?), updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ? AND id = ?;
            """,
            (effective_engine, effective_lang, user_id, real_course_id),
        )
        conn.commit()
        chunks_indexed = append_chunks_in_fts(conn, real_course_id, all_chunks, user_id=user_id)
        total_nodes_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM course_nodes WHERE user_id = ? AND course_id = ?;",
            (user_id, real_course_id),
        ).fetchone()
        total_node_count = int(total_nodes_row["cnt"]) if total_nodes_row else (len(existing_node_rows) + added_count)
        append_fallback_used = provider_used == "local_fallback"

        return {
            "course_id": real_course_id,
            "course_code": str(existing_row["course_code"] or clean_code),
            "title": str(existing_row["title"] or clean_title),
            "engine_type": effective_engine,
            "detected_language": effective_lang,
            "status": "active",
            "mode": "append",
            "added_nodes": added_count,
            "node_count": total_node_count,
            "chunks_indexed": chunks_indexed,
            "processed_files": processed_files,
            "skipped_files": skipped_files,
            "provider": provider_used,
            "world_metaphor": metaphor,
            "total_chunks": coverage_stats["total_chunks"],
            "sampled_chunks": coverage_stats["sampled_chunks"],
            "total_chars": coverage_stats["total_chars"],
            "sampled_chars": coverage_stats["sampled_chars"],
            "coverage_pct": coverage_stats["coverage_pct"],
            "coverage_warning": coverage_stats["coverage_warning"],
            "multi_pass": False,
            "batches_processed": 1,
            "fallback_used": append_fallback_used,
            "fallback_batches": [1] if append_fallback_used else [],
            "warnings": append_warnings,
            "cache_hit": False,
        }

    metaphor = (world_metaphor or "").strip() or f"Laboratorio central de {clean_title}"

    content_cache_key = compute_ingest_cache_key(
        all_chunks,
        engine_type=effective_engine,
        dominant_language=effective_lang,
        pipeline_version=INGEST_PIPELINE_VERSION,
    )
    cache_hit = False
    cache_model = ""
    ingest_warnings: list[str] = []

    cached_artifact = (
        get_ai_artifact_cache(conn, content_cache_key, artifact_type="ingest_tree", increment_hit=True)
        if cache_enabled
        else None
    )
    cached_nodes = (
        cached_artifact.payload.get("nodes")
        if (cached_artifact is not None and isinstance(cached_artifact.payload.get("nodes"), list))
        else None
    )

    if cached_artifact is not None and cached_nodes:
        _emit_progress(progress_cb, 55, "Contenido encontrado en cache compartida (0 cuota)...")
        _, coverage_stats = _sample_chunks_with_stats(
            all_chunks,
            max_chunks=single_pass_chunks,
            max_chars=single_pass_chars,
        )
        nodes = [dict(n) for n in cached_nodes if isinstance(n, dict)]
        provider_used = "cache"
        cache_hit = True
        cache_model = cached_artifact.model
        multi_pass = bool(cached_artifact.payload.get("multi_pass", False))
        batches_processed = int(cached_artifact.payload.get("batches_processed", 1))
        fallback_used = False
        fallback_batches: list[int] = []
    else:
        total_all_chars = sum(len(c.content) for c in all_chunks)
        exceeds_single_pass = len(all_chunks) > single_pass_chunks or total_all_chars > single_pass_chars
        batches = (
            _group_chunks_into_batches(
                all_chunks,
                batch_max_chunks=55,
                batch_max_chars=34000,
                max_batches=6,
            )
            if exceeds_single_pass
            else []
        )

        _emit_progress(progress_cb, 45, "Construyendo arbol de estudio con IA...")
        if len(batches) >= 2:
            nodes, provider_used, coverage_stats = _generate_multipass_nodes_with_ai(
                course_code=clean_code,
                course_title=clean_title,
                world_metaphor=metaphor,
                batches=batches,
                preferred_provider=preferred_provider,
                explanation_style=explanation_style,
                question_style=question_style,
                engine_type=effective_engine,
                default_language=effective_lang,
            )
            multi_pass = True
            batches_processed = len(batches)
            fallback_batches = list(coverage_stats.get("fallback_batches") or [])
            fallback_used = bool(
                coverage_stats.get("fallback_used") or provider_used in ("local_fallback", "partial_fallback")
            )
            ingest_warnings = list(coverage_stats.get("warnings") or [])
        else:
            digest_text, coverage_stats = _sample_chunks_with_stats(
                all_chunks,
                max_chunks=single_pass_chunks,
                max_chars=single_pass_chars,
            )
            nodes, provider_used = _generate_nodes_with_ai(
                course_code=clean_code,
                course_title=clean_title,
                world_metaphor=metaphor,
                chunks=all_chunks,
                preferred_provider=preferred_provider,
                explanation_style=explanation_style,
                question_style=question_style,
                engine_type=effective_engine,
                default_language=effective_lang,
                digest_text=digest_text,
                warnings_out=ingest_warnings,
            )
            multi_pass = False
            batches_processed = 1
            fallback_used = provider_used == "local_fallback"
            fallback_batches = [1] if fallback_used else []

    _emit_progress(progress_cb, 82, "Guardando arbol de estudio e indice de busqueda...")
    nodes = _normalize_nodes_latex(nodes)
    year_now = datetime.now(UTC).year
    pack_obj = CoursePack(
        schema_version="1.0",
        id=course_id,
        course_code=clean_code,
        title=clean_title,
        language="es",
        engine_type=effective_engine,
        metadata=PackMetadata(
            university_id="local",
            career_ids=[career_id] if career_id else [],
            created_year=year_now,
            updated_year=year_now,
            version="1.0.0",
            authors=["Local BYOF"],
            license="CC-BY-SA-4.0",
            world_metaphor=metaphor,
        ),
        nodes=nodes,
    )

    if (
        cache_enabled
        and not cache_hit
        and not fallback_used
        and provider_used not in ("", "none", "cache", "local_fallback", "partial_fallback")
        and pack_obj.nodes
    ):
        quota_ctx = get_active_quota_context()
        model_used = (
            quota_ctx.calls[-1].model
            if (quota_ctx is not None and quota_ctx.calls and quota_ctx.calls[-1].model)
            else provider_models().get(provider_used, "")
        )
        put_ai_artifact_cache(
            conn,
            cache_key=content_cache_key,
            artifact_type="ingest_tree",
            payload={
                "nodes": [n.model_dump() for n in pack_obj.nodes],
                "engine_type": effective_engine,
                "dominant_language": effective_lang,
                "pipeline_version": INGEST_PIPELINE_VERSION,
                "multi_pass": multi_pass,
                "batches_processed": batches_processed,
                "source_provider": provider_used,
            },
            model=model_used,
        )

    installed_id = install_pack(conn, pack_obj.model_dump(), reset_existing=True, user_id=user_id)
    # Marcar source_type='local' conservando status='active', engine_type y dominant_language
    conn.execute(
        """
        UPDATE courses
        SET source_type = 'local', status = 'active', engine_type = ?, dominant_language = ?, updated_at = CURRENT_TIMESTAMP
        WHERE user_id = ? AND id = ?;
        """,
        (effective_engine, effective_lang, user_id, installed_id),
    )
    chunks_indexed = index_chunks_in_fts(conn, installed_id, all_chunks, user_id=user_id)

    result_payload: dict[str, Any] = {
        "course_id": installed_id,
        "course_code": clean_code,
        "title": clean_title,
        "engine_type": effective_engine,
        "detected_language": effective_lang,
        "status": "active",
        "mode": "replace",
        "added_nodes": len(pack_obj.nodes),
        "node_count": len(pack_obj.nodes),
        "chunks_indexed": chunks_indexed,
        "processed_files": processed_files,
        "skipped_files": skipped_files,
        "provider": provider_used,
        "world_metaphor": metaphor,
        "total_chunks": coverage_stats["total_chunks"],
        "sampled_chunks": coverage_stats["sampled_chunks"],
        "total_chars": coverage_stats["total_chars"],
        "sampled_chars": coverage_stats["sampled_chars"],
        "coverage_pct": coverage_stats["coverage_pct"],
        "coverage_warning": coverage_stats["coverage_warning"],
        "multi_pass": multi_pass,
        "batches_processed": batches_processed,
        "fallback_used": fallback_used,
        "fallback_batches": fallback_batches,
        "warnings": ingest_warnings,
        "cache_hit": cache_hit,
    }
    if cache_model:
        result_payload["cache_model"] = cache_model
    return result_payload


def _resolve_fts_course_keys(
    conn: DbConnection,
    course_id_or_code: str,
    *,
    user_id: str = "local",
) -> tuple[str, list[str]]:
    row = resolve_course_row(conn, course_id_or_code, user_id=user_id)
    keys: set[str] = {course_id_or_code}
    clean_slug = re.sub(r"[^a-z0-9]+", "-", course_id_or_code.strip().lower()).strip("-")
    if clean_slug:
        keys.add(f"local-{clean_slug}")
    if row is not None:
        real_id = str(row["id"])
        keys.add(real_id)
        if row["course_code"]:
            keys.add(str(row["course_code"]))
            code_slug = re.sub(r"[^a-z0-9]+", "-", str(row["course_code"]).strip().lower()).strip("-")
            if code_slug:
                keys.add(f"local-{code_slug}")
    else:
        real_id = course_id_or_code
    return real_id, sorted(k for k in keys if k)


def list_course_files(
    conn: DbConnection,
    course_id_or_code: str,
    *,
    user_id: str = "local",
) -> dict[str, Any]:
    """Lista los archivos unicos indexados en ChunkSearchStore para un ramo del usuario."""
    real_id, keys = _resolve_fts_course_keys(conn, course_id_or_code, user_id=user_id)
    files = ChunkSearchStore(conn).list_files(user_id=user_id, course_keys=keys)
    return {"course_id": real_id, "files": files}


def delete_course_file(
    conn: DbConnection,
    course_id_or_code: str,
    filename: str,
    *,
    user_id: str = "local",
) -> dict[str, Any]:
    """Elimina los chunks de un archivo del usuario en ChunkSearchStore y devuelve cuantos quedan."""
    real_id, keys = _resolve_fts_course_keys(conn, course_id_or_code, user_id=user_id)
    deleted_chunks = ChunkSearchStore(conn).delete_file(
        user_id=user_id,
        course_keys=keys,
        filename=filename,
    )
    conn.commit()
    remaining_info = list_course_files(conn, course_id_or_code, user_id=user_id)
    return {
        "course_id": real_id,
        "deleted_file": filename,
        "deleted_chunks": deleted_chunks,
        "remaining_files": len(remaining_info["files"]),
        "files": remaining_info["files"],
    }
