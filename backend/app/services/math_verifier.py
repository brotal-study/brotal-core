"""Verificador numerico determinista neuro-simbolico ligero (v1.6.0, 0 dependencias externas).

Usa un evaluador seguro por whitelist de AST + `math` (cero `eval()` crudo) para:
- Parsear respuestas estudiantiles: enteros, decimales, fracciones (`3/4`), porcentajes (`75%`),
  notacion cientifica (`1.5e-3`), montos con miles chilenos (`$120.000`, `120.000`, `1.250.000,5`),
  constantes (`pi`, `e`) y funciones (`sqrt`, `ln`, `log`, `exp`, `sin`, `cos`, `tan`, `abs`).
- Verificar respuestas `numeric_solve` con tolerancia relativa y absoluta devolviendo un veredicto
  estructurado para inyectar al evaluador IA y al fallback offline.
- Verificar respuestas `math_error` comparando determinísticamente el paso seleccionado.
- Ofrecer utilidades compartidas de guarda anti-moneda para texto matematico (`preprocess_math_markdown`).
"""
from __future__ import annotations

import ast
import math
import re
from collections.abc import Callable
from typing import Any

MAX_EXPR_CHARS = 256
MAX_AST_NODES = 80
MAX_EXPONENT_ABS = 1000.0

_SAFE_CONSTANTS: dict[str, float] = {
    "pi": math.pi,
    "e": math.e,
    "tau": math.tau,
}


def _safe_log(*args: float) -> float:
    if len(args) == 1:
        return math.log10(args[0])
    if len(args) == 2:
        return math.log(args[0], args[1])
    raise ValueError("log requiere 1 o 2 argumentos")


def _safe_factorial(val: float) -> float:
    if not math.isfinite(val) or val < 0 or val > 170 or val != int(val):
        raise ValueError("factorial fuera de rango permitido")
    return float(math.factorial(int(val)))


_SAFE_FUNCTIONS: dict[str, Callable[..., float]] = {
    "sqrt": math.sqrt,
    "ln": math.log,
    "log": _safe_log,
    "log10": math.log10,
    "log2": math.log2,
    "exp": math.exp,
    "abs": abs,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "floor": lambda x: float(math.floor(x)),
    "ceil": lambda x: float(math.ceil(x)),
    "round": lambda x: float(round(x)),
    "factorial": _safe_factorial,
}

_FUNC_NAMES_RE = "|".join(sorted(_SAFE_FUNCTIONS.keys(), key=len, reverse=True))
_CONST_NAMES_RE = "|".join(sorted(_SAFE_CONSTANTS.keys(), key=len, reverse=True))
_KNOWN_IDENT_RE = re.compile(rf"^(?:{_FUNC_NAMES_RE}|{_CONST_NAMES_RE})$")

# Patrones para deteccion de moneda fuera de bloques $$...$$
_CURRENCY_START_RE = re.compile(r"^\$(\d[\d.,]*)(?=$|\s|[,.;:)\]])")
_MATH_OP_OR_CMD_RE = re.compile(r"(?:\\[a-zA-Z]+|[=+\-*/^_<>|{}()])")
_PROSE_WORDS_RE = re.compile(r"\b[a-zA-ZáéíóúÁÉÍÓÚñÑ]{3,}\s+[a-zA-ZáéíóúÁÉÍÓÚñÑ]{2,}\b")
_PROTECTED_SEGMENT_RE = re.compile(r"(```[\s\S]*?```|\$\$[\s\S]*?\$\$|`[^`\n]+`)")
_LATEX_DISPLAY_DELIM_RE = re.compile(r"(?<!\\)\\\[([\s\S]+?)(?<!\\)\\\]")
_LATEX_INLINE_DELIM_RE = re.compile(r"(?<!\\)\\\(([^\n]+?)(?<!\\)\\\)")

_JUNK_MATH_UNITS: frozenset[str] = frozenset(
    {
        "null",
        "none",
        "n/a",
        "na",
        "adimensional",
        "dimensionless",
        "unidades",
        "unidad",
        "unit",
        "units",
        "z",
        "z-score",
        "z score",
        "puntaje z",
        "probabilidad",
        "probability",
        "sin unidad",
        "sin unidades",
        "ninguna",
        "ninguno",
        "proporcion",
        "proporción",
        "ratio",
        "razon",
        "razón",
        "valor",
        "numero",
        "número",
        "-",
        "—",
    }
)


def sanitize_math_unit(raw_unit: Any) -> str | None:
    """Normaliza `unit` eliminando valores vacios, adimensionales o basura ('null', 'z', 'probabilidad', etc.)."""
    if raw_unit is None or isinstance(raw_unit, bool):
        return None
    cleaned = str(raw_unit).strip()
    if not cleaned:
        return None
    norm = re.sub(r"\s+", " ", cleaned.strip("()[]{}\"'")).strip().lower()
    if not norm or norm in _JUNK_MATH_UNITS:
        return None
    return cleaned


def safe_math_tolerances(
    tolerance_rel: Any = 0.02,
    tolerance_abs: Any = 1e-4,
    *,
    cap_rel_max: float | None = 0.5,
) -> tuple[float, float]:
    """Devuelve tolerancias (tol_rel, tol_abs) seguras contra None, negativos o doble 0.0."""
    if tolerance_rel is None or isinstance(tolerance_rel, bool):
        tol_rel = 0.02
    else:
        try:
            tol_rel = float(tolerance_rel)
            if not math.isfinite(tol_rel) or tol_rel < 0.0 or (cap_rel_max is not None and tol_rel > cap_rel_max):
                tol_rel = 0.02
        except (TypeError, ValueError):
            tol_rel = 0.02

    if tolerance_abs is None or isinstance(tolerance_abs, bool):
        tol_abs = 1e-4
    else:
        try:
            tol_abs = float(tolerance_abs)
            if not math.isfinite(tol_abs) or tol_abs < 0.0:
                tol_abs = 1e-4
        except (TypeError, ValueError):
            tol_abs = 1e-4

    if tol_rel <= 0.0 and tol_abs <= 0.0:
        return (0.02, 1e-4)
    return (tol_rel, tol_abs)


def normalize_latex_delimiters(raw: str) -> str:
    """Convierte delimitadores LaTeX `\\[...\\]` -> `$$...$$` y `\\(...\\)` -> `$...$` fuera de bloques/spans de codigo."""
    if not raw or (r"\(" not in raw and r"\[" not in raw):
        return raw

    def _repl_display(match: re.Match[str]) -> str:
        raw_inner = match.group(1)
        inner = raw_inner.strip()
        if not inner:
            return match.group(0)
        if "\n" in raw_inner:
            return f"$$\n{inner}\n$$"
        return f"$${inner}$$"

    def _repl_inline(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if not inner:
            return match.group(0)
        return f"${inner}$"

    parts = _PROTECTED_SEGMENT_RE.split(raw)
    out: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            out.append(part)
        else:
            converted = _LATEX_DISPLAY_DELIM_RE.sub(_repl_display, part)
            converted = _LATEX_INLINE_DELIM_RE.sub(_repl_inline, converted)
            out.append(converted)
    return "".join(out)


def normalize_eval_prompt_latex(prompt: dict[str, Any]) -> dict[str, Any]:
    """Normaliza delimitadores LaTeX en `question`, `rubric_points` e `interaction_data` sin tocar `starter_code`."""
    item = dict(prompt)
    if isinstance(item.get("question"), str):
        item["question"] = normalize_latex_delimiters(item["question"])
    if isinstance(item.get("rubric_points"), list):
        item["rubric_points"] = [
            normalize_latex_delimiters(pt) if isinstance(pt, str) else pt
            for pt in item["rubric_points"]
        ]
    idata = item.get("interaction_data")
    if isinstance(idata, dict):
        new_idata = dict(idata)
        if isinstance(new_idata.get("steps"), list):
            new_idata["steps"] = [
                normalize_latex_delimiters(s) if isinstance(s, str) else s
                for s in new_idata["steps"]
            ]
        for key in ("expected_latex", "correction_latex", "hint_es"):
            if isinstance(new_idata.get(key), str):
                new_idata[key] = normalize_latex_delimiters(new_idata[key])
        item["interaction_data"] = new_idata
    return item


def _escape_currency_in_line(line: str) -> str:
    """Escapa simbolos `$` monetarios en una linea de prosa preservando formulas `$...$` validas."""
    out: list[str] = []
    n = len(line)
    i = 0

    while i < n:
        ch = line[i]
        # Preservar secuencias ya escapadas (ej. \$100.000)
        if ch == "\\" and i + 1 < n:
            out.append(line[i : i + 2])
            i += 2
            continue

        if ch != "$":
            out.append(ch)
            i += 1
            continue

        # Ignorar delimitadores dobles $$ sueltos
        if i + 1 < n and line[i + 1] == "$":
            out.append("$$")
            i += 2
            continue

        # Buscar siguiente $ no escapado en la misma linea (que no sea $$)
        close_idx = -1
        j = i + 1
        while j < n:
            if line[j] == "\\" and j + 1 < n:
                j += 2
                continue
            if line[j] == "$":
                if j + 1 < n and line[j + 1] == "$":
                    j += 2
                    continue
                close_idx = j
                break
            j += 1

        tail = line[i:]
        is_currency_head = bool(_CURRENCY_START_RE.match(tail))

        if is_currency_head:
            if close_idx != -1:
                inner = line[i + 1 : close_idx]
                next_after_close = line[close_idx + 1] if close_idx + 1 < n else ""
                inner_no_text = re.sub(r"\\text\{[^}]*\}", "", inner)
                looks_like_real_math = (
                    bool(inner.strip())
                    and not inner.endswith((" ", "\t"))
                    and not next_after_close.isdigit()
                    and bool(_MATH_OP_OR_CMD_RE.search(inner_no_text))
                    and not bool(_PROSE_WORDS_RE.search(inner_no_text))
                )
                if looks_like_real_math:
                    out.append(line[i : close_idx + 1])
                    i = close_idx + 1
                    continue
            out.append(r"\$")
            i += 1
            continue

        # No comienza con monto monetario: si forma un par $...$ valido en la linea, preservarlo completo
        if close_idx != -1:
            inner = line[i + 1 : close_idx]
            next_after_close = line[close_idx + 1] if close_idx + 1 < n else ""
            if inner.strip() and not inner.startswith((" ", "\t")) and not inner.endswith((" ", "\t")) and not next_after_close.isdigit():
                out.append(line[i : close_idx + 1])
                i = close_idx + 1
                continue

        out.append(ch)
        i += 1

    return "".join(out)


def preprocess_math_markdown(raw: str) -> str:
    """Normaliza delimitadores `\\(...\\)`/`\\[...\\]` y escapa montos monetarios (`$100.000`, `$50`) como `\\$`.

    Espejo exacto en Python del helper `preprocessMathMarkdown` del frontend para tests y TTS.
    """
    if not raw:
        return raw
    normalized = normalize_latex_delimiters(raw)
    if "$" not in normalized:
        return normalized
    parts = _PROTECTED_SEGMENT_RE.split(normalized)
    processed: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            # Bloque de codigo cercado, bloque $$...$$ o codigo inline `...`
            processed.append(part)
        else:
            lines = part.split("\n")
            processed.append("\n".join(_escape_currency_in_line(ln) for ln in lines))
    return "".join(processed)


def _replace_latex_fracs(expr: str) -> str:
    """Reemplaza expresiones simples `\\frac{a}{b}` por `((a)/(b))` de forma iterativa."""
    pattern = re.compile(r"\\(?:d?frac)\s*\{([^{}]+)\}\s*\{([^{}]+)\}")
    prev = expr
    for _ in range(6):
        updated = pattern.sub(r"((\1)/(\2))", prev)
        if updated == prev:
            break
        prev = updated
    return prev


def _replace_latex_sqrt(expr: str) -> str:
    pattern = re.compile(r"\\sqrt\s*\{([^{}]+)\}")
    prev = expr
    for _ in range(6):
        updated = pattern.sub(r"sqrt(\1)", prev)
        if updated == prev:
            break
        prev = updated
    return prev


def _normalize_number_token(token: str, *, prefer_chilean_thousands: bool, had_currency: bool) -> str:
    """Normaliza separadores de miles y decimales en un token numerico individual."""
    if "." in token and "," in token:
        if token.rfind(",") > token.rfind("."):
            # Formato chileno/europeo: 1.250.000,50 -> 1250000.50
            return token.replace(".", "").replace(",", ".")
        # Formato anglosajon: 1,250,000.50 -> 1250000.50
        return token.replace(",", "")

    if token.count(".") >= 2:
        # Multiples puntos: 1.200.000 -> 1200000
        if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", token):
            return token.replace(".", "")
        return token

    if token.count(",") >= 2:
        # Multiples comas: 1,200,000 -> 1200000
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+", token):
            return token.replace(",", "")
        return token

    if "." in token:
        left, right = token.split(".", 1)
        if (
            prefer_chilean_thousands
            and len(right) == 3
            and right.isdigit()
            and left.isdigit()
            and left != "0"
            and (had_currency or len(left) >= 2 or right.endswith("00"))
        ):
            return f"{left}{right}"
        return token

    if "," in token:
        left, right = token.split(",", 1)
        if not prefer_chilean_thousands and len(right) == 3 and right.isdigit() and left.isdigit() and left != "0":
            return f"{left}{right}"
        # En espanol, una coma unica es separador decimal (0,75 -> 0.75)
        return f"{left}.{right}"

    return token


def _strip_trailing_unit(expr: str) -> str:
    """Elimina sufijos de unidades fisicas o financieras al final (ej. 'CLP', 'm/s', 'kg', 'UF')."""
    s = expr.strip()
    if not s:
        return s

    # Quitar unidades entre parentesis al final solo tras un digito y con letras/simbolos de unidad: "120.000 (CLP)"
    s = re.sub(
        r"(?<=\d)\s+\((?=[^)]*[A-Za-z%°$€£])[A-Za-z%°/$^0-9\s€£-]{1,18}\)\s*$",
        "",
        s,
    ).strip()

    # Quitar unidades textuales sueltas al final separadas por espacio (preservando constantes pi/e)
    unit_tail_re = re.compile(
        r"\s+([A-Za-zÁÉÍÓÚáéíóúñÑ°$€£µμΩ%]+(?:\s*/\s*[A-Za-z0-9^²³-]+)*(?:\^?-?\d+)?(?:\s+[A-Za-zÁÉÍÓÚáéíóúñÑ]+){0,2})\s*$"
    )
    m = unit_tail_re.search(s)
    if m:
        candidate_tail = m.group(1).strip()
        first_word = re.split(r"[\s/^]", candidate_tail)[0].lower()
        if not _KNOWN_IDENT_RE.match(first_word) and first_word not in ("e", "pi"):
            before = s[: m.start()].strip()
            if before and re.search(r"[\d)%]$", before):
                s = before
    return s


def extract_numeric_candidate(raw: str) -> str:
    """Extrae la expresion candidata de respuesta final desde una respuesta libre o estructurada."""
    text = (raw or "").strip()
    if not text:
        return ""

    # 1. Formato estructurado de MathExerciseInput ("Respuesta final: ...")
    for line in text.splitlines():
        m = re.match(r"^\s*(?:respuesta\s+final|resultado\s+final|valor\s+final)\s*[:=]\s*(.+)$", line, re.IGNORECASE)
        if m:
            cand = m.group(1).strip()
            if cand:
                return cand

    # 2. Si hay varias lineas, priorizar la primera linea con '=' al final o la ultima linea no vacia
    non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(non_empty) == 1:
        candidate = non_empty[0]
    else:
        candidate = non_empty[-1]
        for ln in reversed(non_empty):
            if re.search(r"\d", ln):
                candidate = ln
                break

    # 3. Si viene como asignacion "VAN = $120.000" o "x = 3/4", tomar el lado derecho del ultimo '='
    if "=" in candidate:
        rhs = candidate.rsplit("=", 1)[-1].strip()
        if rhs:
            candidate = rhs

    # 4. Quitar prefijos tipo "R:" o "Resultado:"
    candidate = re.sub(r"^(?:r|resp|respuesta|resultado)\s*[:=]\s*", "", candidate, flags=re.IGNORECASE).strip()
    return candidate


def _prepare_expression(raw: str, *, prefer_chilean_thousands: bool = True) -> str:
    """Limpia y normaliza una expresion matematica antes de parsearla con `ast.parse`."""
    s = extract_numeric_candidate(raw)
    if not s:
        return ""

    # Quitar delimitadores LaTeX externos si el estudiante pego "$...$", "$$...$$", "\(...\)" o "\[...\]"
    s = normalize_latex_delimiters(s)
    s = re.sub(r"^\$+|\$+$", "", s).strip()
    s = re.sub(r"^\\[\(\[]|\\[\)\]]$", "", s).strip()
    # Quitar comandos visuales inofensivos
    s = s.replace(r"\left", "").replace(r"\right", "").replace(r"\,", "").replace(r"\;", "").replace(r"\ ", " ")
    s = s.replace(r"\%", "%")
    s = _replace_latex_fracs(s)
    s = _replace_latex_sqrt(s)
    s = re.sub(r"\\(?:cdot|times)\b", "*", s)
    s = re.sub(r"\\div\b", "/", s)
    s = re.sub(r"\\pi\b", "pi", s)
    s = re.sub(r"\\(ln|log|exp|sin|cos|tan)\b", r"\1", s)
    s = s.replace("{", "(").replace("}", ")")

    # Detectar si tiene prefijo monetario
    had_currency = bool(re.search(r"(?:^|[\s(=+\-*/])(?:CLP|USD|EUR|UF|\$|€|£)\s*\d", s, re.IGNORECASE))
    s = re.sub(r"(?:CLP|USD|EUR|UF)\s*(?=[-+]?\d)", "", s, flags=re.IGNORECASE)
    s = re.sub(r"[$€£]\s*(?=\d)", "", s)

    # Quitar unidades al final (ej. "9.8 m/s^2", "120.000 pesos")
    s = _strip_trailing_unit(s)

    # Normalizar simbolos Unicode
    s = (
        s.replace("−", "-")
        .replace("–", "-")
        .replace("—", "-")
        .replace("×", "*")
        .replace("·", "*")
        .replace("÷", "/")
        .replace("π", "pi")
        .replace("√", "sqrt")
    )

    # Soportar "1.5 x 10^-3" o "2 x 10^4" (cuando 'x' se usa como signo de multiplicacion)
    s = re.sub(r"(?<=\d)\s*[xX]\s*(?=10\s*\^)", "*", s)

    # Soportar notacion cientifica con coma decimal (1,5e-3 -> 1.5e-3) antes de tokenizar numeros
    s = re.sub(r"(?<!\d)(\d+),(\d+)([eE][+-]?\d+)", r"\1.\2\3", s)

    # Normalizar tokens numericos (respetando exponentes e-3 / E+5)
    def _num_repl(match: re.Match[str]) -> str:
        num_part = match.group(1)
        exp_part = match.group(2) or ""
        if exp_part:
            # Con exponente cientifico nunca interpretar punto como separador de miles
            norm = _normalize_number_token(num_part, prefer_chilean_thousands=False, had_currency=False)
            return f"{norm}{exp_part}"
        return _normalize_number_token(
            num_part,
            prefer_chilean_thousands=prefer_chilean_thousands,
            had_currency=had_currency,
        )

    s = re.sub(r"(?<![A-Za-z0-9_])(\d+(?:[.,]\d+)*)([eE][+-]?\d+)?", _num_repl, s)

    # Convertir porcentajes "75%" o "(3/4)%" -> "(75/100)"
    s = re.sub(r"(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*%", r"(\1/100)", s)
    s = re.sub(r"\)\s*%", r"/100)", s)

    # Potencias '^' -> '**'
    s = s.replace("^", "**")

    # Multiplicacion implicita segura: 2pi -> 2*pi, 2(3+1) -> 2*(3+1), )( -> )*(, 2sqrt(2) -> 2*sqrt(2)
    # sin romper notacion cientifica (1.5e-3, 2.4E+5)
    s = re.sub(r"(\d|\))\s*\(", r"\1*(", s)
    s = re.sub(rf"(\))\s*(?=(?:{_FUNC_NAMES_RE}|{_CONST_NAMES_RE})\b)", r"\1*", s)
    s = re.sub(
        rf"(\d)\s*(?!(?:[eE][+-]?\d))(?=(?:{_FUNC_NAMES_RE}|{_CONST_NAMES_RE})\b)",
        r"\1*",
        s,
    )

    return s.strip()


def _count_ast_nodes(node: ast.AST) -> int:
    return sum(1 for _ in ast.walk(node))


def _eval_ast_node(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _eval_ast_node(node.body)

    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise TypeError("Solo se permiten constantes numericas")
        val = float(node.value)
        if not math.isfinite(val):
            raise ValueError("Constante no finita")
        return val

    if isinstance(node, ast.UnaryOp):
        operand = _eval_ast_node(node.operand)
        if isinstance(node.op, ast.UAdd):
            return +operand
        if isinstance(node.op, ast.USub):
            return -operand
        raise TypeError("Operador unario no permitido")

    if isinstance(node, ast.BinOp):
        left = _eval_ast_node(node.left)
        right = _eval_ast_node(node.right)
        if isinstance(node.op, ast.Add):
            res = left + right
        elif isinstance(node.op, ast.Sub):
            res = left - right
        elif isinstance(node.op, ast.Mult):
            res = left * right
        elif isinstance(node.op, ast.Div):
            if right == 0.0:
                raise ValueError("Division por cero")
            res = left / right
        elif isinstance(node.op, ast.Mod):
            if right == 0.0:
                raise ValueError("Modulo por cero")
            res = left % right
        elif isinstance(node.op, ast.Pow):
            if abs(right) > MAX_EXPONENT_ABS:
                raise ValueError("Exponente fuera de rango seguro")
            if left < 0 and not float(right).is_integer():
                raise ValueError("Potencia fraccionaria de base negativa")
            res = math.pow(left, right)
        else:
            raise TypeError("Operador binario no permitido")
        if not math.isfinite(res):
            raise ValueError("Resultado numerico no finito")
        return float(res)

    if isinstance(node, ast.Name):
        ident = node.id.lower()
        if ident in _SAFE_CONSTANTS:
            return _SAFE_CONSTANTS[ident]
        raise ValueError(f"Identificador no permitido: {node.id}")

    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            raise TypeError("Solo se permiten llamadas directas a funciones matematicas")
        if node.keywords:
            raise ValueError("No se permiten argumentos con nombre")
        fn_name = node.func.id.lower()
        fn = _SAFE_FUNCTIONS.get(fn_name)
        if fn is None:
            raise ValueError(f"Funcion no permitida: {node.func.id}")
        args = [_eval_ast_node(arg) for arg in node.args]
        if not args or len(args) > 2:
            raise ValueError("Cantidad de argumentos invalida")
        res = float(fn(*args))
        if not math.isfinite(res):
            raise ValueError("Resultado de funcion no finito")
        return res

    raise ValueError(f"Nodo AST no permitido: {type(node).__name__}")


def _parse_single_mode(raw: str, *, prefer_chilean_thousands: bool) -> float | None:
    prepared = _prepare_expression(raw, prefer_chilean_thousands=prefer_chilean_thousands)
    if not prepared or len(prepared) > MAX_EXPR_CHARS:
        return None
    # Bloquear acceso a dunders / atributos antes siquiera de parsear
    if "__" in prepared:
        return None
    try:
        tree = ast.parse(prepared, mode="eval")
    except SyntaxError:
        return None
    if _count_ast_nodes(tree) > MAX_AST_NODES:
        return None
    try:
        val = _eval_ast_node(tree)
    except (ValueError, ZeroDivisionError, OverflowError, TypeError):
        return None
    return val if math.isfinite(val) else None


def parse_numeric_expression(raw: str) -> float | None:
    """Evalua de forma segura una expresion numerica del estudiante usando AST whitelist."""
    return _parse_single_mode(raw, prefer_chilean_thousands=True)


def _compute_errors(parsed: float, expected: float, tolerance_rel: float, tolerance_abs: float) -> tuple[bool, float, float]:
    abs_err = abs(parsed - expected)
    rel_err = abs_err / abs(expected) if abs(expected) > 1e-12 else abs_err
    is_close = abs_err <= tolerance_abs or (abs(expected) > 1e-12 and rel_err <= tolerance_rel)
    return (is_close, round(abs_err, 8), round(rel_err, 8))


def verify_numeric_answer(
    student_answer: str,
    expected_value: float,
    *,
    tolerance_rel: float | None = 0.02,
    tolerance_abs: float | None = 1e-4,
    unit: str | None = None,
) -> dict[str, Any]:
    """Compara deterministicamente la respuesta numerica contra `expected_value`.

    Devuelve un dict estructurado:
    `{parsed_value, expected_value, is_close, abs_error, rel_error, error_hint}`.
    """
    exp_val = float(expected_value)
    tol_rel, tol_abs = safe_math_tolerances(tolerance_rel, tolerance_abs, cap_rel_max=None)
    clean_unit = sanitize_math_unit(unit)
    raw_candidate = extract_numeric_candidate(student_answer)

    parsed = _parse_single_mode(student_answer, prefer_chilean_thousands=True)
    alt_parsed = _parse_single_mode(student_answer, prefer_chilean_thousands=False)

    if parsed is None and alt_parsed is not None:
        parsed = alt_parsed

    if parsed is None:
        return {
            "parsed_value": None,
            "expected_value": exp_val,
            "is_close": False,
            "abs_error": None,
            "rel_error": None,
            "error_hint": "No se pudo extraer un valor numérico evaluable de la respuesta del estudiante.",
        }

    is_close, abs_err, rel_err = _compute_errors(parsed, exp_val, tol_rel, tol_abs)

    # Si hubo ambiguedad miles vs decimal (ej. 12.345 o 1,250) y la interpretacion alterna si coincide, aceptarla
    if not is_close and alt_parsed is not None and alt_parsed != parsed:
        alt_close, alt_abs, alt_rel = _compute_errors(alt_parsed, exp_val, tol_rel, tol_abs)
        if alt_close:
            parsed, is_close, abs_err, rel_err = alt_parsed, alt_close, alt_abs, alt_rel

    # Edge cases de unidad '%':
    # (a) expected_value en puntos porcentuales (ej. 75 o 0.5 representando 0.5%) cuando el alumno escribe "75%" o "0.5%"
    # (b) expected_value como proporcion <= 1.0 (ej. 0.75) cuando el alumno escribe "75" guiado por el badge "%"
    unit_is_pct = bool(clean_unit and ("%" in clean_unit or "porc" in clean_unit.lower()))
    if not is_close and unit_is_pct:
        if "%" in raw_candidate:
            scaled = parsed * 100.0
            sc_close, sc_abs, sc_rel = _compute_errors(scaled, exp_val, tol_rel, tol_abs)
            if sc_close:
                parsed, is_close, abs_err, rel_err = scaled, sc_close, sc_abs, sc_rel
        elif abs(exp_val) <= 1.0:
            scaled = parsed / 100.0
            sc_close, sc_abs, sc_rel = _compute_errors(scaled, exp_val, tol_rel, tol_abs)
            if sc_close:
                parsed, is_close, abs_err, rel_err = scaled, sc_close, sc_abs, sc_rel

    error_hint: str | None = None
    if not is_close:
        if math.isclose(-parsed, exp_val, rel_tol=max(tol_rel, 0.02), abs_tol=max(tol_abs, 1e-4)):
            error_hint = "Signo invertido: el módulo coincide pero el signo es opuesto al esperado."
        elif (
            math.isclose(parsed * 100.0, exp_val, rel_tol=max(tol_rel, 0.02), abs_tol=max(tol_abs, 1e-4))
            or math.isclose(parsed / 100.0, exp_val, rel_tol=max(tol_rel, 0.02), abs_tol=max(tol_abs, 1e-4))
        ):
            error_hint = "Error de escala por factor 100 (probable confusión entre porcentaje y proporción decimal)."
        elif (
            math.isclose(parsed * 1000.0, exp_val, rel_tol=max(tol_rel, 0.02), abs_tol=max(tol_abs, 1e-4))
            or math.isclose(parsed / 1000.0, exp_val, rel_tol=max(tol_rel, 0.02), abs_tol=max(tol_abs, 1e-4))
        ):
            error_hint = "Error de escala por factor 1000 (revisa unidades o separador de miles)."
        elif abs(parsed) > 1e-12 and math.isclose(1.0 / parsed, exp_val, rel_tol=max(tol_rel, 0.02), abs_tol=max(tol_abs, 1e-4)):
            error_hint = "El valor ingresado corresponde al recíproco (1/x) del resultado esperado."
        elif rel_err <= 0.10:
            error_hint = "Resultado cercano pero fuera de tolerancia (posible error de redondeo intermedio)."
        else:
            error_hint = f"El valor obtenido ({parsed:g}) difiere del esperado ({exp_val:g})."

    return {
        "parsed_value": round(parsed, 8),
        "expected_value": exp_val,
        "is_close": is_close,
        "abs_error": abs_err,
        "rel_error": rel_err,
        "error_hint": error_hint,
    }


def parse_math_error_answer(student_answer: str) -> tuple[bool, int | None, str]:
    """Parsea la respuesta de un reto `math_error` devolviendo (is_no_error, selected_step_index_0based, correction)."""
    raw = (student_answer or "").strip()
    if not raw:
        return (False, None, "")

    if re.fullmatch(r"sin\s+error(?:\s*\(.*\))?\.?", raw, re.IGNORECASE):
        return (True, None, "")

    selected_idx: int | None = None
    m_step = re.search(r"paso\s*(?:n[°º]?\s*)?(\d+)", raw, re.IGNORECASE)
    if m_step:
        step_num = int(m_step.group(1))
        if step_num >= 1:
            selected_idx = step_num - 1

    correction = ""
    m_corr = re.search(r"correcci[oó]n\s*[:\-]\s*([\s\S]+)$", raw, re.IGNORECASE)
    if m_corr:
        correction = m_corr.group(1).strip()
    elif selected_idx is not None:
        # Si escribio texto adicional despues del paso sin etiqueta "Correccion:"
        rest = raw[m_step.end() :].strip(" :->\n\t") if m_step else ""
        correction = rest

    return (False, selected_idx, correction)


def verify_math_error_answer(
    student_answer: str,
    interaction_data: dict[str, Any] | None,
) -> dict[str, Any]:
    """Valida deterministicamente si `selected_step_index` coincide con `error_step_index`."""
    data = interaction_data if isinstance(interaction_data, dict) else {}
    raw_steps = data.get("steps")
    steps = [str(s).strip() for s in raw_steps if str(s).strip()] if isinstance(raw_steps, list) else []
    raw_expected = data.get("error_step_index")
    expected_idx: int | None
    if isinstance(raw_expected, bool) or raw_expected is None:
        expected_idx = None
    else:
        try:
            parsed_expected = int(raw_expected)
            if parsed_expected < 0 or (steps and parsed_expected >= len(steps)):
                expected_idx = None
            else:
                expected_idx = parsed_expected
        except (TypeError, ValueError):
            expected_idx = None

    expected_corr = str(data.get("correction_latex") or "").strip() or None
    is_no_error, selected_idx, student_corr = parse_math_error_answer(student_answer)

    if expected_idx is None:
        step_match = is_no_error and selected_idx is None
    else:
        step_match = (not is_no_error) and (selected_idx == expected_idx)

    error_hint: str | None = None
    if not step_match:
        if expected_idx is None:
            error_hint = "La resolución original no contenía errores; correspondía marcar 'Sin error'."
        elif is_no_error:
            error_hint = f"Sí existe un error en el Paso {expected_idx + 1}, pero se marcó 'Sin error'."
        elif selected_idx is None:
            error_hint = f"No se identificó el número de paso erróneo (el error está en el Paso {expected_idx + 1})."
        else:
            error_hint = (
                f"Se seleccionó el Paso {selected_idx + 1}, pero el error está en el Paso {expected_idx + 1}."
            )

    return {
        "selected_step_index": selected_idx,
        "expected_error_step_index": expected_idx,
        "is_no_error_selected": is_no_error,
        "step_match": step_match,
        "has_correction": bool(student_corr),
        "student_correction": student_corr,
        "expected_correction": expected_corr,
        "error_hint": error_hint,
    }
