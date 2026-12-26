"""agents.py — agenții AI: GeminiArchitect (plan/review/conversație) și workerul local (cod prin Ollama)."""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

import requests
from google import genai
from google.genai import types

from config import (
    CONTEXT_CHAR_BUDGET, GEMINI_MODEL, MAX_ATTEMPTS, OLLAMA_URL, QWEN_FAST_MODEL,
    QWEN_KEEP_ALIVE, QWEN_MODEL, QWEN_NUM_CTX, QWEN_NUM_PREDICT, QWEN_PATCH_NUM_CTX,
    QWEN_PATCH_NUM_PREDICT, QWEN_PROMPT_CHAR_BUDGET, QWEN_TEMP_FULL, QWEN_TEMP_PATCH,
    Cancelled, GEMINI_MODELS, is_native_android
)
from model_rules import (
    RULE_ASK_GEMINI,
    RULE_NO_EXPLANATIONS,
    RULE_NO_INVENTED_APIS,
    RULE_PATCH_EXACT,
    RULE_PATCH_EXCERPT,
    RULE_PATCH_FORMAT,
    RULE_EASY_HELP,
    RULE_ENGLISH_COMMENTS,
    RULE_RUNTIME_SAFETY,
    local_model_label,
    lower_effort,
    profile_for,
    rule_need_file,
)
from model_rules import RULE_COMPLETE_BODIES, RULE_EXTERNAL_API, RULE_HONEST_DOWNLOAD, RULE_ALREADY_IMPLEMENTED, RULE_LIBRARIAN, RULE_NEED_FACT, RULE_OWN_TESTS, RULE_PROGRESS_ONCE, RULE_PURE_LOGIC, RULE_REACHABILITY, RULE_SCHOOL, RULE_SYMBOL_BODY, RULE_THINKING_PLAN, RULE_WIRE_CAPABILITIES
from python_android import (architect_instructions as _py_android_architect,
                            is_python_android, normalize_plan_steps,
                            worker_instructions as _py_android_worker)
from scoala import (CODE_REPEAT_PENALTY, EMPTY_KIND_RO, RHYTHM_REFUSAL, RequestRhythm,
                    canonical_request_key, classify_empty_response,
                    parse_already_implemented,
                    apply_symbol_body, brake_requests,
                    context_budget_audit, expire_thinking_plan, lesson_block,
                    micro_contract, gotcha_cards_for, parse_need_fact,
                    parse_own_tests, parse_symbol_body, route_effort,
                    trim_context_sections)

MAX_HISTORY_PAIRS = 8  # perechi (utilizator, Gemini) păstrate în conversație
TRANSIENT_MARKERS = ("429", "500", "503", "unavailable", "resource_exhausted", "overloaded", "deadline")
INVALID_KEY_MARKERS = ("api_key_invalid", "api key not valid", "invalid api key", "permission_denied", "403")
QUOTA_WAIT_LADDER = (60, 180, 600, 900)  # scară blândă de așteptare la epuizare de cotă (secunde, pe runde)
QUOTA_UNLOAD_MIN_WAIT = 600  # de la această așteptare în sus, modelul local e eliberat din RAM
QUOTA_HEARTBEAT_SEC = 60  # semn de viață în timpul așteptărilor de cotă mai lungi de un minut
QUOTA_MAX_TOTAL_WAIT_SEC = 2 * 3600  # după 2 ore de așteptare la același apel: ieșire curată cu raport


class AgentError(RuntimeError):
    """Eroare la comunicarea cu un agent (Gemini sau modelul local/Ollama)."""


class ModelRefusalError(AgentError):
    """Modelul local a refuzat sarcina (refuz de siguranță al modelului).

    Un refuz nu e o eroare de generare: aceeași sarcină identică ar primi
    același refuz, deci încercările nu se ard — fabrica escaladează direct
    la Gemini pentru fișierul curent (PR #32, cazul WizMusic 2026-12-21:
    gpt-oss a răspuns „I'm sorry, but I can't provide that." la MainActivity)."""


#: Fraze de refuz cunoscute (engleză + română). Detecția e conservatoare:
#: fraza trebuie să apară la începutul răspunsului ȘI răspunsul să nu
#: conțină cod (fără fence, fără patch, fără declarații) — un răspuns cu
#: cod care menționează o frază asemănătoare într-un comentariu nu e refuz.
_REFUSAL_PHRASES = (
    "i'm sorry, but i can't", "i am sorry, but i can't",
    "i'm sorry, but i cannot", "i am sorry, but i cannot",
    "sorry, but i can't", "sorry, but i cannot",
    "i can't provide", "i cannot provide",
    "i can't help with", "i cannot help with",
    "i can't assist", "i cannot assist",
    "i'm unable to", "i am unable to",
    "i cannot comply", "i can't comply",
    "i won't be able to", "i will not be able to",
    "îmi pare rău, dar nu pot", "imi pare rau, dar nu pot",
    "nu pot furniza", "nu pot ajuta", "nu pot genera",
    "nu pot îndeplini", "nu pot indeplini",
)

_CODE_MARKERS = (
    "```", "<<<<<<<", "SEARCH", "REPLACE",
    "NEED_FILE:", "ASK_GEMINI:", "NEED_FUNC:",
)


def refusal_problem(text: Optional[str]) -> Optional[str]:
    """Motivul pentru care răspunsul e un refuz al modelului, sau None.

    Conservator: frază de refuz în primele ~400 de caractere și niciun
    semn de cod în tot răspunsul (fence, patch, declarație de funcție/
    clasă/import). Un răspuns cu cod nu e niciodată refuz, chiar dacă
    începe cu o scuză."""
    raw = (text or "").strip()
    if not raw:
        return None
    lowered = raw.lower()
    head = lowered[:400]
    phrase = next((p for p in _REFUSAL_PHRASES if p in head), None)
    if phrase is None:
        return None
    if any(marker in raw for marker in _CODE_MARKERS):
        return None
    if re.search(r"(?m)^\s*(?:package|import|class|interface|object|def|fun|function|public|private|protected)\b", raw):
        return None
    return (f"Modelul local a refuzat sarcina (răspunsul începe cu «{phrase}…» "
            "și nu conține cod).")



# --------------------------------------------------------------------------- #
# Utilitare comune
# --------------------------------------------------------------------------- #
def _check_cancel(cancel: Optional[threading.Event]) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled()

def _sleep_cancellable(seconds: int, cancel: Optional[threading.Event]) -> None:
    """Așteaptă `seconds` secunde, verificând la fiecare 0.25s dacă s-a apăsat Stop."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        _check_cancel(cancel)
        time.sleep(min(0.25, max(0.0, end - time.monotonic())))

_RETRY_DELAY_RES = (
    re.compile(r"retrydelay[^0-9]*(\d+(?:\.\d+)?)\s*s"),
    re.compile(r"retry in (\d+(?:\.\d+)?)\s*s"),
    re.compile(r"retry[- ]after[^0-9]*(\d+(?:\.\d+)?)"),
)

def _parse_retry_delay_seconds(msg: str) -> Optional[int]:
    """Timpul de așteptare cerut de Google în eroarea de cotă („retry in 26s" / `retryDelay`).

    Returnează secundele prins între 5 și 900, sau None dacă eroarea nu poartă un timp."""
    lowered = msg.lower()
    for rx in _RETRY_DELAY_RES:
        match = rx.search(lowered)
        if match:
            return max(5, min(900, int(round(float(match.group(1))))))
    return None

def _quota_wait_sleep(wait_sec: int, cancel: Optional[threading.Event],
                      on_status: Optional[Callable[[str], None]]) -> None:
    """Așteaptă resetarea cotei: Stop verificat la 0,25 s; la așteptări >60 s,
    semn de viață la fiecare minut, cu ora următoarei reîncercări."""
    end = time.monotonic() + wait_sec
    next_beat = time.monotonic() + QUOTA_HEARTBEAT_SEC
    heartbeat = wait_sec > QUOTA_HEARTBEAT_SEC and on_status is not None
    while True:
        _check_cancel(cancel)
        now = time.monotonic()
        remaining = end - now
        if remaining <= 0:
            return
        if heartbeat and now >= next_beat:
            retry_at = time.strftime("%H:%M:%S", time.localtime(time.time() + remaining))
            on_status(f"⏳ Încă aștept cota Gemini; următoarea încercare la {retry_at}")
            next_beat += QUOTA_HEARTBEAT_SEC
            continue
        nap = min(0.25, remaining)
        if heartbeat:
            nap = min(nap, max(0.0, next_beat - now))
        time.sleep(nap)

def run_cancellable(func: Callable[[], Any], cancel: Optional[threading.Event]) -> Any:
    """Rulează o funcție blocantă într-un thread și o abandonează dacă se apasă Stop."""
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = func()
        except BaseException as exc:  # noqa: BLE001 - propagăm orice eroare în thread-ul apelant
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    while thread.is_alive():
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        thread.join(0.2)
    if "error" in box:
        raise box["error"]
    return box.get("value")


def normalize_rel(path: str) -> str:
    """Normalizează o cale relativă din plan; returnează '' dacă e nesigură."""
    rel = str(path).strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    parts = [p for p in rel.lstrip("/").split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return ""
    return "/".join(parts)


# --------------------------------------------------------------------------- #
# Hartă numerotată de fișiere (PR #6): modelul local cere fișiere prin cifră,
# nu prin cale lungă — căile exacte sunt punctul slab al unui model mic.
# --------------------------------------------------------------------------- #
FILE_INDEX_LIMIT = 80

# Roluri standard per tip de proiect: cale (sau sufix de cale) -> rol într-o linie.
# Ordinea contează: fișierele standard apar primele în index, în ordinea de aici.
STANDARD_FILE_ROLES: dict[str, dict[str, str]] = {
    "android (kotlin vechi)": {
        "gradle/libs.versions.toml": "Gradle version catalog (dependency aliases and versions)",
        "app/build.gradle.kts": "app module build config (dependencies, SDK versions)",
        "build.gradle.kts": "root build config (plugins)",
        "settings.gradle.kts": "Gradle settings (modules, repositories)",
        "gradle.properties": "Gradle properties (AndroidX flags)",
        "app/src/main/AndroidManifest.xml": "Android manifest (permissions, activities)",
        "/res/values/strings.xml": "string resources",
        "/res/values/colors.xml": "color resources",
        "/res/values/themes.xml": "theme/style resources",
        "/res/values/styles.xml": "style resources",
        "/res/values/dimens.xml": "dimension resources",
    },
    "python": {
        "requirements.txt": "Python dependencies (pip)",
        "pyproject.toml": "project metadata and dependencies",
        "main.py": "entry point",
    },
    "android": {
        "app.json": "app identity (name, package, version, app_type) for the packaging robot",
        "ui.json": "screen description (theme, elements and actions) for the fixed template",
        "main.py": "Python entry point with the action functions",
        "requirements.txt": "Python dependencies (pip, via Chaquopy)",
    },
    "web": {
        "index.html": "entry page",
        "package.json": "JS dependencies and scripts",
    },
    "c++": {
        "CMakeLists.txt": "CMake build config",
        "main.cpp": "entry point",
    },
    "java": {
        "pom.xml": "Maven build config (dependencies)",
        "build.gradle": "Gradle build config (dependencies)",
        "build.gradle.kts": "Gradle build config (dependencies)",
    },
}


def _standard_role(rel: str, project_type: str) -> str:
    """Rolul standard al unui fișier: potrivire exactă, apoi sufix de cale; '' dacă nu e standard."""
    roles = STANDARD_FILE_ROLES.get((project_type or "").strip().lower(), {})
    if rel in roles:
        return roles[rel]
    for key, role in roles.items():
        if key.startswith("/") and rel.endswith(key):
            return role
    return ""


def build_file_index(project_files: Optional[list[str]], project_type: str,
                     limit: int = FILE_INDEX_LIMIT) -> list[tuple[int, str, str]]:
    """Index numerotat stabil: fișierele standard primele (în ordinea rolurilor),
    restul alfabetic. Returnează [(număr, cale, rol)] cu numerotare de la 1.

    Determinist pentru aceeași listă de intrare — aplicat de două ori dă același
    rezultat, deci promptul și rezolvarea NEED_FILE văd aceeași hartă."""
    seen: list[str] = []
    for f in project_files or []:
        norm = normalize_rel(f)
        if norm and norm not in seen:
            seen.append(norm)
    roles = STANDARD_FILE_ROLES.get((project_type or "").strip().lower(), {})
    standard: list[str] = []
    for key in roles:
        for rel in seen:
            if rel == key or (key.startswith("/") and rel.endswith(key)):
                if rel not in standard:
                    standard.append(rel)
    rest = sorted(rel for rel in seen if rel not in standard)
    ordered = (standard + rest)[:limit]
    return [(i + 1, rel, _standard_role(rel, project_type)) for i, rel in enumerate(ordered)]


def format_file_index(index: list[tuple[int, str, str]]) -> str:
    """Rândurile indexului pentru prompt: `3. gradle/libs.versions.toml — rol`."""
    lines = []
    for num, rel, role in index:
        lines.append(f"{num}. {rel} — {role}" if role else f"{num}. {rel}")
    return "\n".join(lines)


def resolve_need_request(request: str, index_paths: list[str]) -> Optional[tuple[str, str]]:
    """Rezolvă o cerere NEED_FILE la (cale_reală, simbol) sau None.

    Acceptă: cifră (`3`), cifră:Simbol (`3:Song`), cale (`a/b.py`),
    cale:Simbol (`gradle/libs.versions.toml:libs`). Ordinea rezolvării:
    cifră → index; cale exactă; cale cu segmente-placeholder în față
    (`path/to/gradle/libs.versions.toml` → se taie segmentele până la
    potrivirea exactă); potrivire unică după numele fișierului.
    Basename ambiguu (mai multe fișiere cu același nume) → None."""
    raw = (request or "").strip().replace("\\", "/").strip("`'\"")
    if not raw or "\x00" in raw:
        return None
    path_part, symbol = raw, ""
    if ":" in raw:
        head, _, tail = raw.rpartition(":")
        if head and re.fullmatch(r"[\w$]+", tail.strip()):
            path_part, symbol = head.strip(), tail.strip()
    paths = [p for p in (normalize_rel(p) for p in index_paths or []) if p]
    # PR #54: «2:ui.json» e aceeași cerere canonică precum «2» (număr +
    # numele fișierului) — se servește la fel, nu «nu poate fi citit».
    # La fel «ui.json:ui.json» / «cale:fișier.ext» cu coada = numele fișierului.
    if ":" in raw and not symbol:
        head, _, tail = raw.rpartition(":")
        head, tail = head.strip(), tail.strip()
        if head.isdigit() and 1 <= int(head) <= len(paths):
            if tail == paths[int(head) - 1].rsplit("/", 1)[-1]:
                return paths[int(head) - 1], ""
            # număr + alt nume de fișier cunoscut: numele decide
            matches = [p for p in paths if p.rsplit("/", 1)[-1] == tail]
            if len(matches) == 1:
                return matches[0], ""
        if tail and "." in tail:
            matches = [p for p in paths if p.rsplit("/", 1)[-1] == tail]
            if len(matches) == 1:
                return matches[0], ""
    # 1) Cifră → index
    if path_part.isdigit():
        num = int(path_part)
        if 1 <= num <= len(paths):
            return paths[num - 1], symbol
        return None
    norm = normalize_rel(path_part)
    if not norm:
        return None
    # 2) Cale exactă
    if norm in paths:
        return norm, symbol
    # 3) Taie segmentele din față (placeholder-uri ca `path/to/`) până la potrivire exactă
    parts = norm.split("/")
    for start in range(1, len(parts)):
        cand = "/".join(parts[start:])
        if cand in paths:
            return cand, symbol
    # 4) Potrivire unică după numele fișierului
    base = parts[-1]
    matches = [p for p in paths if p.rsplit("/", 1)[-1] == base]
    if len(matches) == 1:
        return matches[0], symbol
    return None


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n… [tăiat]"


def _clip_signature_blocks(text: str, limit: int) -> str:
    """Taie o hartă de semnături pe fișiere întregi, nu la mijlocul unui vecin.

    PR #36: `_clip` simplu tăia harta de semnături în mijlocul blocului
    unui vecin — metodele de după tăietură dispăreau din prompt, iar
    modelul le credea inexistente (cazul getDuration). Blocurile sunt
    grupate pe fișier (o linie neindentată `cale:` urmată de linii
    indentate); blocurile care nu încap sunt omise întregi și numite în
    nota de final, ca modelul să le ceară cu NEED_FILE."""
    if len(text or "") <= limit:
        return text or ""
    blocks: list[tuple[str, str]] = []
    current_name = ""
    current_lines: list[str] = []
    for line in (text or "").splitlines():
        if line and not line[0].isspace() and line.rstrip().endswith(":"):
            if current_lines:
                blocks.append((current_name, "\n".join(current_lines)))
            current_name = line.rstrip()[:-1]
            current_lines = [line]
        elif current_lines:
            current_lines.append(line)
        else:
            current_lines = [line]
    if current_lines:
        blocks.append((current_name, "\n".join(current_lines)))
    if len(blocks) <= 1:
        return _clip(text, limit)
    kept: list[str] = []
    omitted: list[str] = []
    used = 0
    for name, block in blocks:
        if used + len(block) + 1 <= limit:
            kept.append(block)
            used += len(block) + 1
        else:
            omitted.append(name or "?")
    if omitted:
        kept.append(
            f"({len(omitted)} file(s) omitted from this map for budget — "
            f"request them with NEED_FILE: {', '.join(omitted[:12])})")
    return "\n".join(kept)


def _clip_middle(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = max(limit // 2, 1)
    return text[:half] + "\n… [partea din mijloc a fost omisă] …\n" + text[-half:]


def parse_json(text: str) -> dict[str, Any]:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        data = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise
        data = json.loads(text[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("Răspunsul JSON nu este un obiect.")
    return data


def _extract_json_object(raw: Optional[str]) -> Optional[dict[str, Any]]:
    """Extrage tolerant primul obiect JSON dintr-un răspuns (garduri ```, proză în jur).

    Returnează dict-ul sau None dacă nu se poate parsa nimic — spre deosebire de
    `parse_json`, nu ridică excepții (folosit de review-ul structurat)."""
    if not raw or not str(raw).strip():
        return None
    text = str(raw).strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except ValueError:
        pass
    # Fallback: primul obiect {...} cu acolade echilibrate, respectând string-urile.
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    data = json.loads(text[start:idx + 1])
                    return data if isinstance(data, dict) else None
                except ValueError:
                    return None
    return None


def _requirement_tokens(desc: str) -> set[str]:
    """Tokenii normalizați ai unei cerințe (fără prefix R#, punctuație, majuscule)."""
    text = re.sub(r"^\s*R\d+\s*[:.\-]?\s*", "", str(desc or ""), flags=re.I)
    return set(re.findall(r"[a-z0-9_]+", text.lower()))


def _requirements_similar(a: str, b: str) -> bool:
    """Două cerințe spun același lucru? (similaritate conservatoare pe tokeni)

    Cazul real (MainActivity, 2026-12-21): R1≈R10 (performSearch),
    R2≈R11 (controale player), R3≈R12 (startDownload), R4=R13 (tab-uri),
    R5≈R14 (update) — contractul + auditul au repetat aceleași cerințe cu
    formulări ușor diferite. Similar = Jaccard ≥ 0,72 pe tokeni SAU un set
    de tokeni îl conține pe celălalt în proporție ≥ 0,85. Cerințele de
    legare a capacităților („Capability: ...") sunt precizări, nu duplicate:
    nu se scot niciodată prin similaritate. Duplicatele exacte (același
    text normalizat) se scot însă întotdeauna — a doua îmbinare audit +
    plase nu are voie să dubleze aceeași cerință de legare."""
    norm_a = re.sub(r"[^a-z0-9_]+", " ", str(a or "").lower()).strip()
    norm_b = re.sub(r"[^a-z0-9_]+", " ", str(b or "").lower()).strip()
    if norm_a and norm_a == norm_b:
        return True
    if "capability:" in str(a).lower() or "capability:" in str(b).lower():
        return False
    ta, tb = _requirement_tokens(a), _requirement_tokens(b)
    if not ta or not tb:
        return False
    inter = len(ta & tb)
    union = len(ta | tb)
    if union and inter / union >= 0.72:
        return True
    smaller = min(len(ta), len(tb))
    return smaller > 0 and inter / smaller >= 0.85


def dedupe_requirements(reqs: list[dict]) -> tuple[list[dict], int]:
    """Scoate cerințele duplicate/aproape identice; renumerotează R1..Rn.

    Întoarce (cerințe_curățate, câte_duplicate_scoase). Ordinea primei
    apariții se păstrează; cerințele distincte rămân toate."""
    kept: list[dict] = []
    removed = 0
    for req in reqs or []:
        desc = str((req or {}).get("desc", "")).strip()
        if not desc:
            continue
        if any(_requirements_similar(desc, str(k.get("desc", ""))) for k in kept):
            removed += 1
            continue
        kept.append({"id": f"R{len(kept) + 1}", "desc": desc})
    return kept, removed


def _build_step_contract(
    rel: str,
    description: str,
    requirements: Any,
    depends_on: list[str],
    raw_contract: Any = None,
) -> dict[str, Any]:
    """Normalizează contractul primit de la Arhitect; fallback determinist dacă lipsește sau e incomplet."""
    base: dict[str, Any] = {
        "file_path": rel,
        "purpose": str(description or "").strip(),
        "depends_on": list(depends_on or []),
        "exports": [],
        "requirements": [],
        "constraints": [],
    }
    if isinstance(raw_contract, dict):
        purpose = str(raw_contract.get("purpose") or "").strip()
        if purpose:
            base["purpose"] = purpose
        if isinstance(raw_contract.get("exports"), list):
            base["exports"] = [str(x).strip() for x in raw_contract["exports"] if str(x).strip()][:20]
        if isinstance(raw_contract.get("constraints"), list):
            base["constraints"] = [str(x).strip() for x in raw_contract["constraints"] if str(x).strip()][:12]
        raw_reqs = raw_contract.get("requirements")
        if isinstance(raw_reqs, list):
            reqs: list[dict[str, str]] = []
            for idx, item in enumerate(raw_reqs[:20], start=1):
                if isinstance(item, dict):
                    rid = str(item.get("id") or f"R{idx}").strip().upper()
                    desc = str(item.get("desc") or item.get("description") or "").strip()
                else:
                    rid = f"R{idx}"
                    desc = str(item).strip()
                if desc:
                    reqs.append({"id": rid if re.fullmatch(r"R\d+", rid) else f"R{idx}", "desc": desc})
            if reqs:
                base["requirements"], _removed = dedupe_requirements(reqs)
    if not base["requirements"]:
        if isinstance(requirements, list):
            chunks = [str(x).strip() for x in requirements if str(x).strip()]
        else:
            text = requirements if isinstance(requirements, str) else str(requirements or "")
            chunks = [c.strip(" -\t") for c in re.split(r"\n+|(?<=[.!?])\s+(?=[A-Z0-9])", text) if c.strip()]
            if not chunks and text.strip():
                chunks = [text.strip()]
        base["requirements"], _removed = dedupe_requirements(
            [{"id": f"R{i}", "desc": c[:300]} for i, c in enumerate(chunks[:12], start=1)])
    return base


def format_contract_compact(contract: Optional[dict]) -> str:
    """Format compact pentru promptul modelului local: ~200-500 caractere, fără JSON brut risipitor."""
    if not isinstance(contract, dict) or not contract:
        return ""
    lines = ["FILE CONTRACT (authoritative; implement exactly):"]
    lines.append(f"Path: {contract.get('file_path', '')}")
    purpose = str(contract.get("purpose") or "").strip()
    if purpose:
        lines.append(f"Purpose: {purpose}")
    exports = contract.get("exports") or []
    if exports:
        lines.append("Exports (exact signatures/names):")
        lines.extend(f"  - {e}" for e in exports)
    reqs = contract.get("requirements") or []
    if reqs:
        lines.append("Requirements (satisfy in order):")
        for r in reqs:
            if isinstance(r, dict):
                lines.append(f"  {r.get('id', 'R?')}: {r.get('desc', '')}")
    deps = contract.get("depends_on") or []
    if deps:
        lines.append("Depends on: " + ", ".join(str(d) for d in deps))
    constraints = contract.get("constraints") or []
    if constraints:
        lines.append("Constraints: " + "; ".join(str(c) for c in constraints))
    return "\n".join(lines)


def _android_layer_rank(path: str) -> int:
    """Ordinea straturilor Android: Gradle -> Manifest -> res -> data/model -> viewmodel -> ui."""
    p = path.replace("\\", "/")
    if p.endswith("settings.gradle.kts") or p.endswith("settings.gradle"):
        return 0
    if p.endswith("build.gradle.kts") or p.endswith("build.gradle"):
        return 1
    if p.endswith("AndroidManifest.xml"):
        return 2
    if "/res/values/" in p:
        return 3
    if "/res/" in p:
        return 4
    if "/data/" in p or "/model/" in p:
        return 5
    if "ViewModel" in p:
        return 6
    if "/ui/" in p or p.endswith("MainActivity.kt"):
        return 7
    return 5


ANDROID_STAGE_NAMES = {
    1: "configurație și resurse",
    2: "modele de date",
    3: "manageri și servicii",
    4: "piese de interfață",
    5: "fișiere de legătură",
}


def _android_base_stage(path: str) -> int:
    """Etapa de bază a unui fișier Android, dedusă din drum (schema PR #24).

    1 configurație/resurse, 2 modele, 3 manageri/servicii, 4 piese UI,
    5 fișiere de legătură (activitățile, după nume)."""
    p = path.replace("\\", "/")
    low = p.lower()
    name = p.rsplit("/", 1)[-1]
    if (name in ("settings.gradle.kts", "settings.gradle", "build.gradle.kts",
                 "build.gradle", "gradle.properties", "libs.versions.toml",
                 "AndroidManifest.xml")
            or "/res/" in p or low.startswith("res/")):
        return 1
    if name.endswith("Activity.kt") or name.endswith("Activity.java"):
        return 5
    if "/model/" in low or "/models/" in low:
        return 2
    if ("/ui/adapter/" in low or "/adapter/" in low or "/adapters/" in low
            or name.endswith("Adapter.kt") or name.endswith("Adapter.java")
            or name.endswith("Fragment.kt") or name.endswith("Fragment.java")
            or name.endswith("ViewModel.kt") or name.endswith("ViewModel.java")
            or "/ui/" in low or "/view/" in low or "/views/" in low
            or "/widget/" in low or "/widgets/" in low):
        return 4
    return 3


def classify_android_stages(steps: list[dict[str, Any]],
                            entry_file: str = "") -> dict[str, int]:
    """Clasifică fișierele planului pe etapele schemei Android.

    Fișier de legătură (etapa 5): punctul de intrare și activitățile, plus
    orice fișier ale cărui dependențe de cod acoperă mai multe etape
    anterioare — el leagă piesele ușoare între ele, deci se generează
    ultimul, cu semnăturile reale ale vecinilor deja pe disc (cazul
    MainActivity din WizMusic, reparat de mai multe ori împotriva unor
    vecini care se schimbau). Detectarea se face din dependențele planului
    și ale contractelor, nu doar după nume."""
    base = {s["path"]: _android_base_stage(s["path"]) for s in steps}
    stages = dict(base)
    for step in steps:
        path = step["path"]
        if path == entry_file:
            stages[path] = 5
            continue
        if base[path] == 5:
            continue
        deps = [str(d) for d in step.get("depends_on") or []]
        contract = step.get("contract")
        if isinstance(contract, dict):
            deps += [str(d) for d in contract.get("depends_on") or []]
        dep_stages = {base[d] for d in deps if d in base and base[d] in (2, 3, 4)}
        if len(dep_stages) >= 3 or (base[path] == 4 and len(dep_stages) >= 2):
            stages[path] = 5
    return stages


def _android_stage_order(steps: list[dict[str, Any]],
                         entry_file: str = "") -> list[dict[str, Any]]:
    """Ordonează pașii Android pe etape, cu dependențele respectate (Kahn).

    La fiecare pas se emite fișierul gata (dependențele lui sunt deja emise)
    cu etapa cea mai mică: piesele ușoare întâi, fișierele de legătură la
    final, punctul de intrare ultimul. Ciclurile cad pe ordinea etapelor,
    fără blocaj."""
    stages = classify_android_stages(steps, entry_file)
    by_path = {s["path"]: s for s in steps}
    index = {s["path"]: i for i, s in enumerate(steps)}
    deps: dict[str, list[str]] = {}
    for path, step in by_path.items():
        raw = [str(d) for d in step.get("depends_on") or []]
        contract = step.get("contract")
        if isinstance(contract, dict):
            raw += [str(d) for d in contract.get("depends_on") or []]
        deps[path] = [d for d in dict.fromkeys(raw) if d in by_path and d != path]
    emitted: list[dict[str, Any]] = []
    done: set[str] = set()
    remaining = set(by_path)
    while remaining:
        ready = [p for p in remaining if all(d in done for d in deps[p])]
        candidates = ready or list(remaining)  # ciclu: emitem pe etape, nu blocăm
        candidates.sort(key=lambda p: (stages[p], _android_layer_rank(p), index[p]))
        pick = candidates[0]
        if pick == entry_file and len(candidates) > 1:
            pick = candidates[1]  # punctul de intrare rămâne ultimul
        emitted.append(by_path[pick])
        done.add(pick)
        remaining.discard(pick)
    return emitted


def order_steps_by_stage(steps: list[dict[str, Any]], entry_file: str = "",
                         project_type: str = "") -> list[dict[str, Any]]:
    """Ordinea de generare: schema pe etape la Android, topologică în rest."""
    if is_native_android(project_type):
        return _android_stage_order(steps, entry_file)
    return _topo_sort_steps(steps, entry_file=entry_file, project_type=project_type)


def _topo_sort_steps(steps: list[dict[str, Any]], entry_file: str = "",
                     project_type: str = "") -> list[dict[str, Any]]:
    """Sortează topologic: dependențele întâi, entry_file ultimul. Ciclurile păstrează ordinea inițială.

    La Android ordinea urmează schema pe etape (PR #24): configurație și
    resurse, modele, manageri, piese UI, fișiere de legătură la final."""
    if is_native_android(project_type):
        return _android_stage_order(steps, entry_file)
    by_path = {s["path"]: s for s in steps}
    visited: set[str] = set()
    visiting: set[str] = set()
    ordered: list[dict[str, Any]] = []

    def visit(path: str) -> None:
        if path in visited or path in visiting or path not in by_path:
            return
        visiting.add(path)
        for dep in by_path[path].get("depends_on", []):
            visit(dep)
        visiting.discard(path)
        visited.add(path)
        ordered.append(by_path[path])

    for step in steps:
        visit(step["path"])
    if entry_file and entry_file in by_path:
        entry = by_path[entry_file]
        ordered = [s for s in ordered if s["path"] != entry_file] + [entry]
    return ordered


def _clean_steps(raw: Any, entry_file: str = "", project_type: str = "") -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        rel = normalize_rel(item.get("path", ""))
        if not rel or rel in seen:
            continue
        seen.add(rel)
        description = str(item.get("description", "")).strip()
        requirements_raw = item.get("requirements", "")
        deps_raw = item.get("depends_on", [])
        deps = [normalize_rel(d) for d in deps_raw if isinstance(d, str)] if isinstance(deps_raw, list) else []
        deps = [d for d in deps if d and d != rel]
        contract = _build_step_contract(rel, description, requirements_raw, deps, item.get("contract"))
        if isinstance(requirements_raw, list):
            req_text = "\n".join(f"{r['id']}: {r['desc']}" for r in contract["requirements"])
        else:
            req_text = str(requirements_raw).strip() or "\n".join(
                f"{r['id']}: {r['desc']}" for r in contract["requirements"]
            )
        try:
            estimated = int(item.get("estimated_lines") or 0)
        except (TypeError, ValueError):
            estimated = 0
        steps.append({
            "path": rel,
            "description": description,
            "requirements": req_text or description,
            "depends_on": deps,
            "contract": contract,
            "estimated_lines": max(0, min(2000, estimated)),
        })
    return _topo_sort_steps(steps, entry_file=entry_file, project_type=project_type)


# --------------------------------------------------------------------------- #
# Android: fișa de proiect (android_spec.json) și constrângerile ei
# --------------------------------------------------------------------------- #
def normalize_android_spec(raw_spec: Any, fallback_name: str = "AutoDevApp") -> dict[str, Any]:
    """Normalizează fișa Android a arhitectului: pachet, paradigmă UI, SDK și versiuni fixate."""
    rs = raw_spec if isinstance(raw_spec, dict) else {}
    folder = re.sub(r"[^A-Za-z0-9_]", "_", str(rs.get("app_name") or fallback_name)).lower()
    if not folder or folder[0].isdigit():
        folder = "app_" + folder
    package = str(rs.get("package_name") or f"com.autodev.{folder}").strip()
    ui_mode = str(rs.get("ui_mode") or "COMPOSE").strip().upper()
    if ui_mode not in ("COMPOSE", "XML"):
        ui_mode = "COMPOSE"

    def _int_or(key: str, default: int) -> int:
        try:
            return int(rs.get(key) or default)
        except (TypeError, ValueError):
            return default

    return {
        "app_name": str(rs.get("app_name") or fallback_name),
        "package_name": package,
        "application_id": package,
        "namespace": package,
        "ui_mode": ui_mode,
        "compile_sdk": _int_or("compile_sdk", 35),
        "min_sdk": _int_or("min_sdk", 26),
        "target_sdk": _int_or("target_sdk", 35),
        "agp_version": str(rs.get("agp_version") or "8.7.2"),
        "kotlin_version": str(rs.get("kotlin_version") or "2.0.21"),
        "compose_bom": str(rs.get("compose_bom") or "2024.12.01"),
        "dependencies": [str(d) for d in (rs.get("dependencies") or []) if str(d).strip()],
    }


def android_constraints_from_spec(spec: dict[str, Any]) -> list[str]:
    """Constrângerile imuabile derivate din fișa Android (pachet, SDK, paradigmă UI unică)."""
    pkg = spec.get("package_name", "")
    mode = spec.get("ui_mode", "COMPOSE")
    constraints = [
        f"Android package/namespace/applicationId MUST be exactly {pkg} (or a subpackage).",
        f"SDK: compileSdk={spec.get('compile_sdk')}, minSdk={spec.get('min_sdk')}, "
        f"targetSdk={spec.get('target_sdk')}; AGP={spec.get('agp_version')}; Kotlin={spec.get('kotlin_version')}.",
    ]
    if mode == "COMPOSE":
        constraints.append(
            "UI_MODE=COMPOSE: use ComponentActivity + setContent {}; FORBIDDEN: res/layout/*.xml, "
            "findViewById, ViewBinding, AppCompatActivity.")
        constraints.append(f"Use Compose BOM {spec.get('compose_bom')} exactly; do not mix other Compose versions.")
    else:
        constraints.append(
            "UI_MODE=XML: use AppCompatActivity + XML layouts/ViewBinding; "
            "FORBIDDEN: androidx.compose.*, @Composable, composeOptions.")
    return constraints


def inject_android_constraints(steps: list[dict], spec: dict[str, Any]) -> list[dict]:
    """Adaugă constrângerile din fișa Android în contractul fiecărui pas (fără duplicate)."""
    extra = android_constraints_from_spec(spec)
    for step in steps or []:
        contract = step.get("contract")
        if isinstance(contract, dict):
            current = list(contract.get("constraints") or [])
            for item in extra:
                if item not in current:
                    current.append(item)
            contract["constraints"] = current
    return steps


def _format_files(contents: Optional[dict[str, str]]) -> str:
    if not contents:
        return "(niciun conținut disponibil)"
    return "\n\n".join(f"### {rel}\n```\n{code}\n```" for rel, code in contents.items())


def _format_context(context: dict[str, str]) -> str:
    """Contextul de fișiere pentru prompturile incrementale/Gradle (buget per fișier)."""
    if not context:
        return "(none)"
    parts: list[str] = []
    budget_left = CONTEXT_CHAR_BUDGET
    for path, code in context.items():
        if budget_left < 400:
            break
        chunk = f"Other project file {path}:\n```\n{_clip(code, max(400, min(CONTEXT_CHAR_BUDGET, budget_left - 100)))}\n```"
        parts.append(chunk)
        budget_left -= len(chunk)
    return "\n\n".join(parts)


# --------------------------------------------------------------------------- #
# Gemini — Arhitect + Reviewer
# --------------------------------------------------------------------------- #
ARCHITECT_SYSTEM = """Ești Arhitectul software și Reviewer-ul unui sistem cu doi agenți.
Un model local (prin Ollama; numele exact al modelului curent îți este dat mai jos) scrie codul, CÂTE UN FIȘIER PE RÂND, pe un laptop cu
16 GB RAM și GTX 4 GB VRAM, fără să vadă tot proiectul și cu un context limitat. Tu planifici proiectul
în fișiere mici și verifici fiecare fișier cu o matrice strictă R#/exports.

Reguli obligatorii de planificare:
- Fiecare fișier are maximum ~120 de linii (ideal 60-100), cu o singură responsabilitate. Dacă un fișier
  ar depăși 120 de linii, împarte-l în module mai mici.
- Pentru FIECARE fișier produci o fișă-contract completă: purpose, exports (semnături exacte),
  requirements numerotate R1, R2, ... (atomice, verificabile), depends_on și constraints.
- exports trebuie să conțină semnăturile exacte (nume, parametri, tip returnat) pe care celelalte
  fișiere le vor folosi. Nu lăsa semnături vagi.
- requirements: fiecare R# descrie UN comportament verificabil (ex.: "R2: loadTasks() calls
  repo.getTasks() on viewModelScope and maps exceptions to the Error state."). Maximum 12 cerințe per fișier.
- depends_on listează DOAR fișierele ale căror semnături sunt necesare pentru a scrie fișierul curent.
- ORDINE TOPOLOGICĂ OBLIGATORIE: dependențele întâi, entry_file ULTIMUL. Pentru C++/Java, modulele de
  bază înaintea main; pentru Web, CSS/JS/assets înaintea index.html; pentru Android:
  Gradle -> Manifest -> res/values -> data/model -> viewmodel -> ui.
- Pentru Android: fixezi o singură paradigmă UI (COMPOSE sau XML, niciodată amestecate), un singur
  package_name/applicationId și versiuni SDK/AGP/Kotlin consistente în toate fișierele. La planificare
  completezi OBLIGATORIU câmpul `android_spec` complet (app_name, package_name, ui_mode, SDK-uri,
  versiuni AGP/Kotlin/Compose BOM, dependențe) — devine fișa imuabilă a proiectului.
- Pentru FIECARE fișier estimezi `estimated_lines` (numărul aproximativ de linii al fișierului final);
  fișierele mari (>100 de linii) vor fi generate incremental, în pași mici.
- Răspunzi în limba română în câmpurile `message`, `reply` și `summary` (pentru utilizator), dar scrii
  ÎNTOTDEAUNA în limba ENGLEZĂ câmpurile `description`, `requirements` și toate câmpurile contractului
  (purpose, exports, desc, constraints) — sunt pentru modelul local.
- Răspunzi DOAR cu JSON valid conform schemei cerute, fără text în afara JSON-ului.

Reguli per limbaj:
- Proiecte Python: țintă Linux, Python 3.11+, rulează într-un .venv. Doar fișierul de intrare are blocul
  `if __name__ == "__main__":`; celelalte module trebuie să poată fi importate fără efecte secundare
  (fără input(), fără rețea, fără ferestre la import). Dacă folosești biblioteci externe, primul fișier
  din plan este `requirements.txt`.
- Proiecte Android: Kotlin + Gradle, structură standard (app/src/main/...).
- Proiecte Web: HTML5 + CSS3 + JavaScript modern (fără build-step obligatoriu, fișier de intrare
  `index.html`), design responsive și temă dark curată.
- Proiecte C++: C++17/20 standard, fișier de intrare `main.cpp`, cod portabil (Linux și Windows/MinGW),
  fără dependențe externe care nu sunt standard decât dacă utilizatorul le cere explicit.
- Proiecte Java: JDK 17+, structură curată cu fișier de intrare `Main.java` (cu `public static void main`),
  fără dependențe externe obligatorii (sau cu `pom.xml`/`build.gradle` doar dacă se cere).

Reguli stricte de UI/UX (Design 2026):
- Pentru aplicații desktop Python cu GUI, NU folosi Tkinter standard. Folosește PyQt6 (cu Fusion + stylesheet QSS modern) sau CustomTkinter (dark mode), adăugând librăria în requirements.txt.
- Design modern: temă dark curată (#18181b / #27272a), culori de accent moderne (ex. #3b82f6 sau #8b5cf6), colțuri rotunjite (border-radius 8px-10px), spațiere generoasă (padding/margins), etichete clare și placeholder-e pe fiecare câmp de input, butoane cu efect hover și layout aerisit.
- Pentru aplicații Android: folosește Material Design 3 (MaterialComponents / Jetpack Compose sau XML modern cu carduri rotunjite, temă dark/dinamică și spațiere corectă)."""

_STEP_SCHEMA = """{
      "path": "cale/relativă/fișier.ext",
      "description": "rolul fișierului într-o frază (în engleză)",
      "requirements": "rezumat text al cerințelor, în engleză (pentru compatibilitate)",
      "depends_on": ["alte/fișiere/din/proiect de care depinde"],
      "estimated_lines": 80,
      "contract": {
        "purpose": "scopul fișierului într-o frază (în engleză)",
        "exports": ["semnătura exactă 1", "semnătura exactă 2"],
        "requirements": [
          {"id": "R1", "desc": "comportament verificabil 1 (în engleză)"},
          {"id": "R2", "desc": "comportament verificabil 2 (în engleză)"}
        ],
        "constraints": ["constrângere explicită (în engleză)"]
      }
    }"""

ANDROID_SPEC_SCHEMA_SNIPPET = """{
    "app_name": "NumeApp",
    "package_name": "com.autodev.numeapp",
    "ui_mode": "COMPOSE",
    "compile_sdk": 35,
    "min_sdk": 26,
    "target_sdk": 35,
    "agp_version": "8.7.2",
    "kotlin_version": "2.0.21",
    "compose_bom": "2024.12.01",
    "dependencies": ["androidx.activity:activity-compose:1.9.3"]
  }"""

PLAN_SCHEMA = """{
  "message": "scurt răspuns pentru utilizator (2-4 propoziții): ce vei construi",
  "entry_file": "calea fișierului de intrare (Python: ex. main.py; Android: activitatea principală)",
  "android_spec": """ + ANDROID_SPEC_SCHEMA_SNIPPET + """,
  "files": [
    """ + _STEP_SCHEMA + """
  ]
}"""

CHAT_SCHEMA = """{
  "reply": "răspunsul pentru utilizator, în română",
  "entry_file": "(opțional) noul fișier de intrare, doar dacă se schimbă",
  "tasks": [
    """ + _STEP_SCHEMA + """
  ]
}"""

QUESTIONNAIRE_SCHEMA = """{
  "intro": "1-2 propoziții scurte în română: de ce pui aceste întrebări",
  "questions": [
    {
      "id": "q1",
      "question": "Întrebare clară, pe înțelesul oricui, în limba română",
      "multiple": false,
      "options": ["Varianta A", "Varianta B", "Varianta C"]
    }
  ]
}"""

AUDIT_SCHEMA = """{
  "ok": true,
  "summary": "scurt rezumat în română al verificării globale (1-3 propoziții)",
  "contract_audit": [
    {
      "file": "cale/fisier.ext",
      "status": "PASS",
      "missing_exports": [],
      "unmet_requirements": []
    }
  ],
  "tasks": [
    """ + _STEP_SCHEMA + """
  ]
}"""

FINAL_STEPS_SCHEMA = """{
  "summary": "scurt rezumat în română (1-3 propoziții)",
  "steps": [
    {"id": "R1", "file": "cale/fisier.ext", "location": "funcția/simbolul/linia exactă",
     "change": "modificarea exactă, în engleză, pentru modelul local"}
  ]
}"""


def parse_final_steps(data: Any, files: list[str]) -> list[dict[str, str]]:
    """Pașii R1..Rn ai verificării finale, parsați determinist (PR #56).

    Doar pași cu fișier din proiect și modificare concretă; numerotarea se
    rescrie R1..Rn în ordinea primită, duplicatele exacte cad."""
    known = {normalize_rel(f) for f in files}
    steps: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in (data.get("steps") if isinstance(data, dict) else None) or []:
        if not isinstance(item, dict):
            continue
        rel = normalize_rel(str(item.get("file") or ""))
        change = str(item.get("change") or "").strip()
        location = str(item.get("location") or "").strip()
        if not rel or rel not in known or not change:
            continue
        key = (rel, location.lower(), change.lower())
        if key in seen:
            continue
        seen.add(key)
        steps.append({"id": f"R{len(steps) + 1}", "file": rel,
                      "location": location, "change": change})
    return steps


def final_steps_to_tasks(steps: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Pașii grupați pe fișier devin task-uri cu cerințe R# (PR #56).

    Mecanismele existente le iau apoi cerință cu cerință, în grupuri mici
    după înrudire, cu escaladare pe grup la blocaj."""
    by_file: dict[str, list[dict[str, str]]] = {}
    for step in steps:
        by_file.setdefault(step["file"], []).append(step)
    tasks: list[dict[str, Any]] = []
    for rel, file_steps in by_file.items():
        reqs = []
        for step in file_steps:
            where = f" at {step['location']}" if step["location"] else ""
            reqs.append({"id": step["id"],
                         "desc": f"Final-check step {step['id']} in {rel}{where}: {step['change']}"})
        tasks.append({
            "path": rel,
            "description": "Final verification repair (Gemini step-by-step)",
            "requirements": "\n".join(f"{r['id']}: {r['desc']}" for r in reqs),
            "depends_on": [],
            "contract": {"requirements": reqs, "depends_on": []},
        })
    return tasks

# --------------------------------------------------------------------------- #
# PR #63 (designul lui Liviu, 2026-12-26): verificarea completă.
# La butonul de verificare și la final, TOATE fișierele convenției ajung la
# Gemini cu conținut integral, împreună cu erorile/semnalele fabricii, ca
# legăturile dintre fișiere să fie verificate cap-coadă. Niciodată rezumat
# sau fișă în loc de cod; dacă nu încap într-un apel, apeluri legate pe
# grupuri de fișiere înrudite, cu harta completă în fiecare apel.
# --------------------------------------------------------------------------- #
FULL_VERIFICATION_BUDGET = 70000  # caractere de cod per apel Gemini

_WIRING_PRIORITY = ("ui.json", "app.json", "main.py", "requirements.txt")


def group_verification_files(
        contents: dict[str, str],
        budget: int = FULL_VERIFICATION_BUDGET) -> list[dict[str, str]]:
    """Grupează fișierele pentru apeluri legate, fără să piardă niciunul.

    Fișierele de legătură (ui.json/app.json/main.py) merg primele, împreună;
    restul în ordine alfabetică. Un fișier mai mare decât bugetul se împarte
    în părți etichetate `cale (partea i/n)` — conținutul ajunge integral,
    niciodată rezumat."""
    def sort_key(rel: str) -> tuple[int, str]:
        base = rel.rsplit("/", 1)[-1]
        if base in _WIRING_PRIORITY:
            return (_WIRING_PRIORITY.index(base), rel)
        return (len(_WIRING_PRIORITY), rel)

    groups: list[dict[str, str]] = []
    current: dict[str, str] = {}
    used = 0
    for rel in sorted(contents, key=sort_key):
        text = contents[rel] or ""
        if len(text) > budget:
            if current:
                groups.append(current)
                current, used = {}, 0
            parts = [text[i:i + budget]
                     for i in range(0, len(text), budget)] or [""]
            for idx, part in enumerate(parts, 1):
                groups.append({f"{rel} (partea {idx}/{len(parts)})": part})
            continue
        if current and used + len(text) > budget:
            groups.append(current)
            current, used = {}, 0
        current[rel] = text
        used += len(text)
    if current:
        groups.append(current)
    return groups or [{}]


def build_full_verification_prompt(
        goal: str, project_type: str, files: list[str],
        group: dict[str, str], group_idx: int, group_count: int,
        factory_signals: str = "",
        contracts: Optional[dict[str, dict[str, Any]]] = None) -> str:
    """Promptul unui apel de verificare completă (PR #63).

    Fiecare apel poartă harta completă a proiectului, semnalele fabricii și
    conținutul integral al grupului curent de fișiere."""
    listing = "\n".join(f"- {f}" for f in files) or "(niciun fișier)"
    contracts_block = ""
    if contracts:
        rendered = [format_contract_compact(c)
                    for c in contracts.values() if c]
        if rendered:
            contracts_block = ("\n\nFișe-contract salvate:\n"
                               + "\n---\n".join(rendered))
    signals = (factory_signals or "").strip() or (
        "(fabrica nu a semnalat erori deterministe; verifică oricum "
        "legăturile — curat pe plase nu înseamnă legat cap-coadă)")
    return f"""VERIFICARE COMPLETĂ a proiectului ({project_type}) — apelul {group_idx}/{group_count}.
Primești conținutul INTEGRAL al fișierelor din grupul curent, harta completă a proiectului și erorile/semnalele fabricii. Verifică LEGĂTURILE dintre fișiere cap-coadă, nu fiecare fișier izolat.

Cerința inițială a utilizatorului:
{goal}

Harta completă a fișierelor convenției (toate ajung la tine, în apeluri legate):
{listing}
{contracts_block}

ERORILE ȘI SEMNALELE FABRICII (plase deterministe, convenție, chei legate, verificare finală):
{_clip(signals, 8000)}

Conținutul integral al fișierelor din acest apel:
{_format_files(group)}

Verifică strict, urmărind fiecare drum de la utilizator până la rezultat:
1. Fiecare element din ui.json (buton/listă/bifă) numește o acțiune care EXISTĂ în main.py și face ce spune eticheta ei — un buton «Search» care doar comută o setare sau arată un toast e o legătură ruptă, chiar dacă funcția există.
2. Cheile payload citite de fiecare acțiune sunt EXACT id-urile elementelor din ui.json (sau cheile canonice de selecție selected_id/selected_item/selected_index/selected_list); starea internă (playlist, shuffle, repeat) stă în variabile de modul, nu se citește din payload.
3. Returnurile acțiunilor folosesc doar cheile pe care șablonul le aplică (set_text/set_list/set_progress/toast) și id-uri de elemente care EXISTĂ în ui.json; rezultatele unei căutări ajung vizibil în listă, nu doar într-un toast.
4. Apelurile între module (main.py ↔ downloader/player/storage etc.) se potrivesc exact: nume, argumente, tipul returnat folosit corect; importurile există și pachetele din requirements.txt acoperă importurile externe.
5. Drumul principal cerut de utilizator funcționează cap-coadă pe hârtie: intrare → acțiune → modul → rezultat vizibil sau eroare arătată; niciun pas nu se oprește pe tăcute, niciun succes nu e raportat fără dovadă.
6. Fiecare fișier își respectă fișa-contract și cerințele inițiale; fără placeholdere, TODO sau funcții goale pe drumul principal.

Reguli:
- Fiecare pas R1, R2... numește UN fișier din hartă, locul exact (funcție/simbol/linie) și modificarea exactă, în ordinea aplicării; un pas = o modificare mică, verificabilă singură.
- Doar legături rupte sau funcții lipsă reale; nimic cosmetic, nicio descriere de fișier drept corecție.
- Nu cere modificări în fișiere generate de șablonul fabricii (ex. .autodev/) — acelea sunt ale fabricii.
- Dacă legăturile din acest grup sunt corecte, `steps` rămâne gol și summary spune ce drumuri ai verificat.
- `summary` în ROMÂNĂ; `change` în ENGLEZĂ (pentru modelul local).
Răspunde DOAR cu JSON valid, exact în această schemă:
{FINAL_STEPS_SCHEMA}"""

REVIEW_SCHEMA = """{
  "verdict": "OK",
  "summary": "1 propoziție scurtă",
  "exports_check": [
    {"export": "semnătura exactă", "status": "PASS", "detail": "scurt"}
  ],
  "requirements_check": [
    {"id": "R1", "status": "PASS", "detail": "scurt"}
  ],
  "fixes": [
    {"severity": 1, "target": "linia 42 / toggleTask()", "problem": "descriere scurtă", "action": "corecție concretă"}
  ]
}"""


def _normalize_check_items(raw_items: Any, contract_items: list[Any], kind: str) -> list[dict[str, str]]:
    """Potrivește matricea reviewer-ului cu contractul; elementele lipsă devin FAIL."""
    by_key: dict[str, dict[str, str]] = {}
    if isinstance(raw_items, list):
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            key = str(item.get("id") or item.get("export") or "").strip()
            status = str(item.get("status") or "").strip().upper()
            if key and status in ("PASS", "FAIL"):
                by_key[key] = {"status": status, "detail": str(item.get("detail") or "").strip()[:240]}
    normalized: list[dict[str, str]] = []
    for expected in contract_items:
        if kind == "requirements":
            key = str(expected.get("id") if isinstance(expected, dict) else expected)
        else:
            key = str(expected)
        found = by_key.get(key)
        if found is None and kind == "exports":
            for raw_key, raw_val in by_key.items():
                if raw_key == key or raw_key.split("(")[0].strip().endswith(key.split("(")[0].strip()):
                    found = raw_val
                    break
        normalized.append({
            ("id" if kind == "requirements" else "export"): key,
            "status": found["status"] if found else "FAIL",
            "detail": found["detail"] if found else "Neevaluat de reviewer (lipsește din matrice).",
        })
    return normalized


def parse_review_matrix(
    raw: str,
    contract: Optional[dict],
    run_ok: bool,
    run_log: str = "",
) -> tuple[str, list[str], str]:
    """Parser tolerant pentru review-ul JSON. Returnează (verdict, unmet_issues, feedback_pentru_muncitor)."""
    data = _extract_json_object(raw)
    contract = contract or {}
    expected_reqs = contract.get("requirements") or []
    expected_exports = contract.get("exports") or []

    if not isinstance(data, dict):
        detail = (run_log or raw or "Reviewer a returnat un răspuns neparsabil.").strip()[-2000:]
        return "REFA", [detail], f"Fix the validation/review error below:\n{detail}"

    req_checks = _normalize_check_items(data.get("requirements_check"), expected_reqs, "requirements")
    exp_checks = _normalize_check_items(data.get("exports_check"), expected_exports, "exports")

    raw_fixes = data.get("fixes") if isinstance(data.get("fixes"), list) else []
    fixes: list[dict[str, Any]] = []
    for f in raw_fixes:
        if not isinstance(f, dict):
            continue
        try:
            severity = int(f.get("severity") or 3)
        except (TypeError, ValueError):
            severity = 3
        problem = str(f.get("problem") or "").strip()
        action = str(f.get("action") or "").strip()
        target = str(f.get("target") or "").strip()
        if problem or action:
            fixes.append({"severity": min(3, max(1, severity)), "target": target, "problem": problem, "action": action})
    fixes.sort(key=lambda x: x["severity"])

    for check in req_checks:
        if check["status"] != "PASS" and not any(check["id"] in (f["target"] + f["problem"]) for f in fixes):
            fixes.append({"severity": 2, "target": check["id"], "problem": check["detail"],
                          "action": (f"Satisfy {check['id']} as specified in the file contract, "
                                     "using ONLY real peer signatures for cross-file calls: if the "
                                     "contract names a peer method that does not exist in the peer "
                                     "signatures, call the real method that fulfills the intent "
                                     "instead of the absent name.")})
    for check in exp_checks:
        if check["status"] != "PASS":
            fixes.append({"severity": 1, "target": check["export"], "problem": check["detail"],
                          "action": f"Provide the exact export signature: {check['export']}"})
    if not run_ok:
        fixes.insert(0, {"severity": 1, "target": "automated verification",
                         "problem": "Syntax/import/build/run verification failed.",
                         "action": (run_log or "Fix the reported verification error.")[-1500:]})
    # Re-sortăm după adăugarea fix-urilor generate (exporturi/R# lipsă), ca cele critice
    # să nu fie împinse afară din top 5 de fix-urile minore ale reviewer-ului.
    fixes.sort(key=lambda x: x["severity"])

    all_pass = (
        run_ok
        and all(c["status"] == "PASS" for c in req_checks)
        and all(c["status"] == "PASS" for c in exp_checks)
    )
    verdict = "OK" if all_pass else "REFA"
    top_fixes = fixes[:5]
    unmet = [f"[{f['target']}] {f['problem']} -> {f['action']}".strip() for f in top_fixes]
    if verdict == "OK":
        return verdict, [], ""
    bullets = "\n".join(f"- {u}" for u in unmet) or "- Fix all remaining contract mismatches."
    return verdict, unmet, f"Fix ONLY these exact issues in the current version:\n{bullets}"


class GeminiArchitect:
    """Arhitect și Reviewer bazat pe `google-genai` cu rotație automată de chei."""

    def __init__(self, api_key: str | list[str], model: str = GEMINI_MODEL) -> None:
        if isinstance(api_key, str):
            keys = [api_key.strip()] if api_key.strip() else []
        else:
            keys = [k.strip() for k in api_key if k and k.strip()]
        if not keys:
            raise AgentError("Lipsește GEMINI_API_KEY. Adaugă cel puțin o cheie din butonul Setări.")

        self.api_keys: list[str] = keys
        self.key_index: int = 0
        self.preferred_model: str = model  # încercat mereu primul; fallback-ul nu îl suprascrie permanent
        self.client = genai.Client(api_key=self.api_keys[self.key_index])
        self.model = model
        self.history: list[tuple[str, str]] = []
        self.on_status: Optional[Callable[[str], None]] = None
        self.on_quota_wait: Optional[Callable[[], None]] = None
        # Numele modelului local curent (setat de PipelineWorker din
        # selecția utilizatorului), ca prompturile către Gemini să numească
        # muncitorul real, nu un nume scris fix (PR #20).
        self.worker_model: str = ""

    def _switch_to_key(self, idx: int) -> None:
        self.key_index = idx % len(self.api_keys)
        self.client = genai.Client(api_key=self.api_keys[self.key_index])

    def _call_with_retry(self, contents: list[types.Content], config: types.GenerateContentConfig,
                         cancel: Optional[threading.Event]) -> str:
        """Încearcă toate modelele pe cheia curentă, apoi rotește prin toate cheile API disponibile."""
        round_num = 0
        total_waited = 0  # secunde așteptate pe cotă la acest apel (plafon: QUOTA_MAX_TOTAL_WAIT_SEC)
        unloaded = False  # modelul local a fost deja eliberat din RAM în timpul așteptării
        while True:
            round_num += 1
            keys_count = len(self.api_keys)
            invalid_keys: set[int] = set()
            server_hint: Optional[int] = None  # cel mai mare retryDelay cerut de Google în runda curentă

            for offset in range(keys_count):
                current_idx = (self.key_index + offset) % keys_count
                if current_idx != self.key_index:
                    self._switch_to_key(current_idx)
                    if self.on_status:
                        self.on_status(f"🔑 Am trecut automat pe cheia Gemini #{self.key_index + 1}/{keys_count}")

                models_to_try = [self.preferred_model] + [m for m in GEMINI_MODELS if m != self.preferred_model]
                for model_name in models_to_try:
                    _check_cancel(cancel)
                    try:
                        response = run_cancellable(
                            lambda m=model_name: self.client.models.generate_content(
                                model=m, contents=contents, config=config),
                            cancel,
                        )
                        if model_name != self.preferred_model and self.on_status:
                            self.on_status(f"🔄 Gemini a trecut automat pe modelul: {model_name}")
                        self.model = model_name  # doar informativ; ordinea de încercare rămâne pe preferred_model
                        return (response.text or "").strip()
                    except Cancelled:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        msg = str(exc).lower()
                        if any(k in msg for k in INVALID_KEY_MARKERS):
                            invalid_keys.add(self.key_index)
                            if self.on_status:
                                self.on_status(
                                    f"⚠ Cheia Gemini #{self.key_index + 1} e invalidă/expirată; trec la următoarea cheie…"
                                )
                            break  # cheia e problema, nu modelul: trecem la cheia următoare
                        if any(k in msg for k in TRANSIENT_MARKERS):
                            hint = _parse_retry_delay_seconds(msg)
                            if hint:
                                server_hint = max(server_hint or 0, hint)
                            if self.on_status:
                                self.on_status(
                                    f"⚠ Limită/eroare pe {model_name} (cheia #{self.key_index + 1}), încerc următorul…"
                                )
                            continue
                        raise AgentError(f"Eroare Gemini ({model_name}): {exc}") from exc

            if len(invalid_keys) >= keys_count:
                raise AgentError(
                    "Toate cheile Gemini sunt invalide sau expirate. Verifică cheile din Setări (Google AI Studio)."
                )

            # Toate cheile și toate modelele au dat limită în runda curentă
            if total_waited >= QUOTA_MAX_TOTAL_WAIT_SEC:
                raise AgentError(
                    "Cotă Gemini epuizată de peste 2 ore; starea e păstrată — "
                    "reia cu Continuă după resetarea cotei."
                )
            wait_sec = server_hint or QUOTA_WAIT_LADDER[min(round_num - 1, len(QUOTA_WAIT_LADDER) - 1)]
            wait_sec = min(wait_sec, QUOTA_MAX_TOTAL_WAIT_SEC - total_waited)
            unload_now = wait_sec >= QUOTA_UNLOAD_MIN_WAIT and not unloaded
            if unload_now and self.on_quota_wait:
                self.on_quota_wait()
                unloaded = True
            if self.on_status:
                if unload_now:
                    self.on_status(
                        f"⏳ Cotă epuizată pe toate cheile. Am eliberat RAM-ul Ollama și reîncerc peste {wait_sec}s…"
                    )
                elif round_num == 1:
                    self.on_status(
                        f"⏳ Limită atinsă pe toate cheile Gemini. Aștept {wait_sec}s și reîncerc automat…"
                    )
                else:
                    self.on_status(f"⏳ Cotă epuizată pe toate cheile. Reîncerc peste {wait_sec}s…")
            _quota_wait_sleep(wait_sec, cancel, self.on_status)
            total_waited += wait_sec

    def _contents(self, prompt: str, use_history: bool) -> list[types.Content]:
        items: list[types.Content] = []
        if use_history:
            for role, text in self.history:
                items.append(types.Content(role=role, parts=[types.Part.from_text(text=text)]))
        items.append(types.Content(role="user", parts=[types.Part.from_text(text=prompt)]))
        return items

    def _generate(self, prompt: str, json_mode: bool, use_history: bool,
                  cancel: Optional[threading.Event]) -> str:
        contents = self._contents(prompt, use_history)
        system_instruction = ARCHITECT_SYSTEM
        if getattr(self, "worker_model", ""):
            system_instruction += (
                f"\nModelul local curent care scrie codul: "
                f"{local_model_label(self.worker_model)} (prin Ollama)."
            )
        kwargs: dict[str, Any] = {"system_instruction": system_instruction, "temperature": 0.3}
        if json_mode:
            kwargs["response_mime_type"] = "application/json"
        config = types.GenerateContentConfig(**kwargs)
        return self._call_with_retry(contents, config, cancel)

    def _json_call(self, prompt: str, use_history: bool, cancel: Optional[threading.Event]) -> dict[str, Any]:
        current = prompt
        for _ in range(2):
            text = self._generate(current, json_mode=True, use_history=use_history, cancel=cancel)
            try:
                return parse_json(text)
            except ValueError:
                current = prompt + "\n\nRăspunsul tău anterior nu a fost JSON valid. Răspunde DOAR cu obiectul JSON cerut."
        raise AgentError("Gemini nu a returnat un JSON valid după două încercări.")

    def _remember(self, user_text: str, model_text: str) -> None:
        self.history.append(("user", user_text))
        self.history.append(("model", model_text))
        del self.history[:-MAX_HISTORY_PAIRS * 2]

    # ----- planificare ----------------------------------------------------- #
    def plan(self, requirements: str, project_type: str, existing_files: list[str],
             existing_contents: Optional[dict[str, str]] = None,
             cancel: Optional[threading.Event] = None) -> dict[str, Any]:
        """Returnează {"message", "entry_file", "files": [{path, description, requirements, depends_on}]}."""
        existing = "\n".join(f"- {f}" for f in existing_files) or "(folderul este gol)"
        type_rules = ("\n" + _py_android_architect() + "\n") if is_python_android(project_type) else ""
        prompt = f"""Tip proiect: {project_type}
{type_rules}

Cerințele utilizatorului:
{requirements}

Fișiere existente în folderul proiectului:
{existing}

Conținutul fișierelor existente (pentru a ține cont de ele):
{_format_files(existing_contents)}

Sarcină: creează planul de implementare. Dacă există deja cod, nu rescrie ce funcționează; include în plan
doar fișierele noi sau cele care trebuie modificate (la cele existente descrie în `requirements` comportamentul
final complet dorit). Folosește căi relative cu `/`, fără `..`.
Răspunde DOAR cu JSON valid, exact în această schemă:
{PLAN_SCHEMA}"""
        data = self._json_call(prompt, use_history=False, cancel=cancel)
        entry = normalize_rel(str(data.get("entry_file", "")))
        steps = _clean_steps(data.get("files"), entry_file=entry, project_type=project_type)
        if not steps:
            raise AgentError("Planul primit de la Gemini nu conține niciun fișier.")
        paths = {s["path"] for s in steps}
        known = paths | set(existing_files)
        if project_type == "Python" and entry not in known:
            python_files = [s["path"] for s in steps if s["path"].endswith(".py")]
            entry = "main.py" if "main.py" in paths else (python_files[-1] if python_files else "")
            steps = _topo_sort_steps(steps, entry_file=entry, project_type=project_type)
        if is_python_android(project_type):
            # Robotul de plan: doar fișierele convenției, obligatoriile adăugate
            # determinist, intrarea fixată pe main.py. Fără Kotlin pentru muncitor.
            steps, dropped = normalize_plan_steps(steps)
            entry = "main.py"
            steps = _topo_sort_steps(steps, entry_file=entry, project_type=project_type)
            if dropped:
                message_extra = (" Am scos din plan fișierele non-Python ("
                                 + ", ".join(dropped)
                                 + "): șablonul Android îl generează fabrica.")
            else:
                message_extra = ""
        else:
            message_extra = ""
        message = (str(data.get("message", "")).strip() or "Planul este gata, încep implementarea.") + message_extra
        self._remember(requirements, message)
        result: dict[str, Any] = {"message": message, "entry_file": entry, "files": steps}
        if is_native_android(project_type):
            # Fișa Android normalizată; app.py o împacă cu pachetul matriței pregătite
            # și abia apoi injectează constrângerile în contracte (o singură dată, cu pachetul final).
            result["android_spec"] = normalize_android_spec(data.get("android_spec"))
        return result

    # ----- chestionar de clarificare --------------------------------------- #
    def clarify(self, requirements: str, project_type: str,
                cancel: Optional[threading.Event] = None) -> dict[str, Any]:
        """Generează un chestionar interactiv (8-15 întrebări în română) pentru a clarifica cerințele."""
        prompt = f"""Tip proiect: {project_type}

Ideea / cerința inițială a utilizatorului:
{requirements}

Sarcină: creează un chestionar de clarificare cu 8 până la 15 întrebări (câte sunt cu adevărat utile, fără umplutură)
pentru a înțelege exact ce își dorește utilizatorul înainte de a proiecta arhitectura.
Reguli:
- Scrie TOTUL în limba română simplă, prietenoasă, pe înțelesul oricui (evită jargonul inutil).
- Acoperă aspecte concrete: funcționalități principale, interfață/design, stocare date, autentificare/rețea,
  comportament în cazuri speciale, preferințe de utilizare.
- Pentru fiecare întrebare oferă 3-5 variante clare și realiste în `options`.
- Setează `"multiple": true` dacă utilizatorul poate alege mai multe variante, sau `"false"` dacă alege una singură.
Răspunde DOAR cu JSON valid, exact în această schemă:
{QUESTIONNAIRE_SCHEMA}"""
        data = self._json_call(prompt, use_history=False, cancel=cancel)
        raw_q = data.get("questions") or []
        questions: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_q, 1):
            if not isinstance(item, dict):
                continue
            q_text = str(item.get("question", "")).strip()
            opts = [str(o).strip() for o in (item.get("options") or []) if str(o).strip()]
            if not q_text or not opts:
                continue
            questions.append({
                "id": str(item.get("id") or f"q{idx}"),
                "question": q_text,
                "multiple": bool(item.get("multiple", False)),
                "options": opts[:6],
            })
        if not questions:
            raise AgentError("Gemini nu a generat întrebări valide pentru chestionar.")
        intro = str(data.get("intro", "")).strip() or "Răspunde la câteva întrebări scurte ca să construiesc exact ce vrei."
        return {"intro": intro, "questions": questions}

    # ----- review ---------------------------------------------------------- #
    def review(self, rel: str, description: str, requirements: str, code: str, run_log: str,
               project_type: str, attempt: int,
               cancel: Optional[threading.Event] = None,
               contract: Optional[dict] = None,
               peer_signatures: str = "",
               run_ok: bool = True) -> tuple[str, list[str], str]:
        """Review structurat cu matrice R#/exports. Returnează (verdict, unmet, feedback)."""
        contract_text = format_contract_compact(contract) if contract else f"Requirements:\n{_clip(requirements, 4000)}"
        prompt = f"""You are the strict code reviewer for ONE file in a {project_type} project.

File: `{rel}` (attempt {attempt}/{MAX_ATTEMPTS})
Role: {description}

{contract_text}

Peer file signatures (use ONLY these names/signatures for cross-file references):
{_clip_signature_blocks(peer_signatures, 3500) or "(none)"}
{external_api_facts_for(rel, code, requirements)}

Code to review:
```
{_clip_middle(code, 30000)}
```

Automated verification result (syntax / import / build / run):
{_clip(run_log, 4000) or "(no log)"}

Strict review rules:
- Check EVERY required export signature in `exports_check` (PASS or FAIL).
- Check EVERY requirement R1..Rn in `requirements_check` (PASS or FAIL).
- Peer signatures above are GROUND TRUTH for cross-file calls. If a requirement or contract names a peer method that is ABSENT from the peer signatures, do NOT demand that absent name: FAIL only when the code actually calls a non-existent peer method, and in `fixes` name the real peer method(s) that fulfill the intent. Instantiating a peer class (e.g. `player.PlayerController()`) is a valid call, never a non-existent method.
- If the automated verification failed, verdict MUST be `REFA`.
- Set `"verdict": "OK"` ONLY if ALL exports are PASS, ALL requirements are PASS, and there are no runtime/syntax/integration bugs.
- Runtime safety is part of the verdict, REFA on any of these (same principles in every language): an uncaught failure path (Kotlin/Java: suspend/method calling network/process/IO/library execute APIs without try/catch or runCatching returning Result/error state, a UI coroutine launch reaching a cross-file suspend call without try/catch or CoroutineExceptionHandler, a thread/executor task whose exception is never checked; Python: subprocess/requests/urllib or file writes outside try/except, Thread/asyncio targets without exception handling, success reported after a write without verifying the file; C++: system/popen/fopen/stream results used unchecked; Web JS: fetch/XHR without .catch/try-catch/onerror); a user-triggered async action with no visible loading state and no visible success/empty/error outcome; dependent actions active before an external engine/library is initialized AND updated on first start (UI must show preparation state and gate actions until ready); search without an explicit visible trigger as the main path (a magnifier search button next to the field, plus the IME search action on Android or a form submit on Web — debounce alone is not enough); mutually exclusive sections in one overlapping container starting with more than one visible (Android FrameLayout: all but one carry android:visibility="gone"; Web: JS-toggled sections start hidden in HTML/CSS except the first; initial visibility set at startup).
- Do NOT fail for minor formatting or style preferences.
- FAIL if a public capability (method/function) of a peer manager/service/model is left uncalled by this file while this file owns the corresponding user action: starting playback must set the playlist and current index first, delete must remove the stored record together with the file, a filter/search UI must call the filter capability. The fix wires the capability; deleting it is NOT a fix.
- FAIL if success is reported for a produced file without verifying the file exists on disk, or if a download assumes an output extension without requesting the format explicitly.
- FAIL if a progress value documented as percent (0-100) is multiplied by 100 again, or a fraction (0.0-1.0) reaches a 0-100 widget without conversion. Progress is normalized exactly once; the UI clamps to 0-100.
- In `fixes`, list at most 5 concrete issues sorted by severity (1=crash/syntax/wrong signature, 2=missing R#, 3=logic/edge case). Write `problem` and `action` in ENGLISH.
- Respond ONLY with valid JSON matching this schema:
{REVIEW_SCHEMA}"""
        raw = self._generate(prompt, json_mode=True, use_history=False, cancel=cancel)
        return parse_review_matrix(raw, contract, run_ok=run_ok, run_log=run_log)

    # ----- conversație / feedback ------------------------------------------ #
    def chat(self, message: str, project_type: str, files: list[str],
             contents: Optional[dict[str, str]] = None,
             cancel: Optional[threading.Event] = None) -> dict[str, Any]:
        """Feedback ulterior. Returnează {"reply", "entry_file", "tasks": [...]}; `tasks` poate fi gol."""
        listing = "\n".join(f"- {f}" for f in files) or "(niciun fișier)"
        prompt = f"""Proiectul ({project_type}) este deja generat. Utilizatorul trimite un mesaj nou.

Mesajul utilizatorului:
{message}

Fișierele proiectului:
{listing}

Conținutul fișierelor:
{_format_files(contents)}

Dacă mesajul cere modificări, bug-fix-uri sau funcții noi, pune în `tasks` fișierele de creat/modificat
(în ordinea dependențelor), fiecare cu descrierea completă a comportamentului final.
Dacă e doar o întrebare sau o discuție, răspunde în `reply` și lasă `tasks` gol.
Răspunde DOAR cu JSON valid, exact în această schemă:
{CHAT_SCHEMA}"""
        data = self._json_call(prompt, use_history=True, cancel=cancel)
        reply = str(data.get("reply", "")).strip() or "Am înțeles."
        entry = normalize_rel(str(data.get("entry_file", "")))
        tasks = _clean_steps(data.get("tasks"), entry_file=entry, project_type=project_type)
        self._remember(message, reply)
        return {"reply": reply, "entry_file": entry, "tasks": tasks}


    # ----- audit final global ---------------------------------------------- #
    def audit(self, goal: str, project_type: str, files: list[str],
              contents: Optional[dict[str, str]] = None,
              cancel: Optional[threading.Event] = None,
              contracts: Optional[dict[str, dict[str, Any]]] = None) -> dict[str, Any]:
        """Audit global pe contracte: fiecare fișier contra fișei lui + integrarea dintre fișiere.

        Returnează {"ok", "summary", "tasks"}; `ok` doar dacă nu există task-uri și
        niciun contract picat în matricea `contract_audit`."""
        listing = "\n".join(f"- {f}" for f in files) or "(niciun fișier)"
        contracts_block = ""
        if contracts:
            rendered = [format_contract_compact(c) for c in contracts.values() if c]
            if rendered:
                contracts_block = (
                    "\n\nFișe-contract salvate (verifică FIECARE fișier contra fișei lui):\n"
                    + "\n---\n".join(rendered)
                )
        prompt = f"""Proiectul ({project_type}) tocmai a fost generat. Fă un AUDIT FINAL amănunțit pe tot proiectul.

Cerința inițială a utilizatorului:
{goal}

Fișierele proiectului:
{listing}
{contracts_block}

Conținutul fișierelor:
{_format_files(contents)}

Verifică strict:
1. Fiecare fișier își respectă fișa-contract: toate exporturile (semnături exacte) există și toate
   cerințele R1..Rn sunt îndeplinite? Completează `contract_audit` pentru FIECARE fișier cu contract
   (status PASS/FAIL, missing_exports, unmet_requirements).
2. Toate importurile și apelurile dintre fișiere se potrivesc exact (nume de clase, funcții, argumente,
   rute, id-uri XML/HTML, nume de pachete)?
3. Lipsește vreo funcționalitate importantă cerută de utilizator?
4. Există fișiere incomplete, placeholdere (`TODO`, `pass`, NotImplementedError) sau bug-uri evidente de integrare?
5. Siguranță la rulare (aceleași principii pe toate limbajele): există căi de eșec neprins — Kotlin/Java: funcții suspend/metode care cheamă API-uri de rețea/procese/IO/execute fără try/catch cu Result, blocuri launch spre apeluri suspend din alte fișiere fără prindere, thread-uri/task-uri cu excepția neverificată; Python: subprocess/requests/urllib/scrieri în afara try/except, Thread/asyncio fără prindere, succes raportat după scriere fără verificarea fișierului; C++: rezultate system/popen/fopen/fluxuri neverificate; Web: fetch/XHR fără .catch/try/onerror? Acțiunile asincrone arată încărcare și rezultat vizibil (succes/gol/eroare)? Motoarele/bibliotecile externe sunt inițializate și actualizate la prima pornire înainte ca acțiunile dependente să fie active, cu starea de pregătire vizibilă? Căutarea are declanșator explicit vizibil ca drum principal — buton de lupă lângă câmp (plus acțiune IME pe Android sau submit pe Web) — nu doar debounce la tastare? Secțiunile reciproc exclusive dintr-un container suprapus pornesc cu exact una vizibilă (FrameLayout: celelalte cu visibility=gone; Web: secțiunile comutate din JS pornesc ascunse în HTML/CSS în afară de prima), cu vizibilitatea inițială setată la pornire? Fiecare astfel de problemă devine task de reparație, ca o neconformitate de contract.

Reguli:
- Pune `"ok": true` și `"tasks": []` DOAR dacă toate contractele trec (toate PASS) și integrarea e corectă.
- Pentru fiecare fișier picat pune în `tasks` un pas cu contractul COMPLET actualizat (în engleză).
- Nu cere modificări cosmetice sau de stil. Pune în `tasks` DOAR reparații reale de integrare sau funcții lipsă.
- `description` al fiecărui task numește EROAREA CONCRETĂ (ce lipsește / ce e rupt / ce nu e legat), niciodată doar descrierea fișierului; un fișier fără eroare concretă nu primește task.
- Scrie `summary` în ROMÂNĂ, dar `description`, `requirements` și contractele din `tasks` în ENGLEZĂ (pentru modelul local).
- Verifică și funcționalitatea legată: capacități publice (metode/funcții ale managerilor, serviciilor sau modelelor) nechemate de niciun fișier deși acțiunea UI corespunzătoare există (redare fără setarea listei și a indexului, ștergere fără eliminarea înregistrării stocate, filtrare fără capacitatea de filtrare), succes raportat pentru un fișier produs fără verificarea existenței lui pe disc sau descărcare care presupune extensia fără format cerut explicit, progres înmulțit de două ori cu 100 (procent tratat ca fracție) sau fracție trimisă direct într-un widget 0-100. Pentru fiecare, pune un task de legare/reparație pe fișierul care deține acțiunea sau operația — capacitatea se leagă, nu se șterge.
Răspunde DOAR cu JSON valid, exact în această schemă:
{AUDIT_SCHEMA}"""
        data = self._json_call(prompt, use_history=False, cancel=cancel)
        tasks = _clean_steps(data.get("tasks"), project_type=project_type)
        failed_contracts = [
            c for c in (data.get("contract_audit") or [])
            if isinstance(c, dict) and str(c.get("status", "")).upper() != "PASS"
        ]
        ok = bool(data.get("ok", False)) and not tasks and not failed_contracts
        summary = str(data.get("summary", "")).strip() or (
            "Auditul global a confirmat conformitatea tuturor contractelor."
            if ok else "Auditul a identificat neconformități de contract sau integrare."
        )
        # PR #57: contractele picate cu exporturi/cerințe lipsă numite
        # sunt dovada concretă care lasă task-ul de audit să deschidă
        # muncă; descrierea fișierului singură nu e.
        return {"ok": ok, "summary": summary, "tasks": tasks,
                "failed_contracts": failed_contracts}


    def final_repair_steps(self, goal: str, project_type: str, files: list[str],
                           contents: Optional[dict[str, str]], errors: str,
                           cancel: Optional[threading.Event] = None,
                           contracts: Optional[dict[str, dict[str, Any]]] = None) -> dict[str, Any]:
        """Designul lui Liviu (PR #56): la eșecul verificării finale sau al
        compilării, Gemini verifică din nou TOT proiectul, cu erorile exacte
        arătate de fabrică, și spune PAS CU PAS (R1, R2...) unde trebuie
        modificat. Returnează {"summary", "steps", "tasks"}; pașii devin
        cerințe pentru muncitorul local, pe toate limbajele fabricii."""
        listing = "\n".join(f"- {f}" for f in files) or "(niciun fișier)"
        contracts_block = ""
        if contracts:
            rendered = [format_contract_compact(c) for c in contracts.values() if c]
            if rendered:
                contracts_block = ("\n\nFișe-contract salvate:\n"
                                   + "\n---\n".join(rendered))
        prompt = f"""Proiectul ({project_type}) e terminat fișier cu fișier, dar VERIFICAREA FINALĂ / COMPILAREA a picat.
Verifică din nou TOT proiectul, cu erorile exacte de mai jos, și spune PAS CU PAS unde trebuie modificat.

Cerința inițială a utilizatorului:
{goal}

Fișierele proiectului:
{listing}
{contracts_block}

Conținutul fișierelor (întregi cât încap; fișele-contract acoperă restul):
{_format_files(contents)}

ERORILE EXACTE arătate de fabrică (convenție / plase / compilare):
{_clip(errors, 6000)}

Reguli:
- Fiecare pas R1, R2... numește UN fișier din listă, locul exact (funcție/simbol/linie) și modificarea exactă.
- Pașii în ordinea în care trebuie aplicați; un pas = o modificare mică, verificabilă singură.
- Doar reparații reale cerute de erori sau de integrarea dintre fișiere; nimic cosmetic.
- Nu cere modificări în fișiere generate de șablonul fabricii (ex. .autodev/) — acelea sunt ale fabricii.
- Aceleași principii pe toate limbajele: legături exacte între fișiere, siguranță la rulare, declanșator vizibil pentru acțiuni.
- `summary` în ROMÂNĂ; `change` în ENGLEZĂ (pentru modelul local).
- Dacă erorile nu cer nicio modificare în codul proiectului, `steps` rămâne gol.
Răspunde DOAR cu JSON valid, exact în această schemă:
{FINAL_STEPS_SCHEMA}"""
        data = self._json_call(prompt, use_history=False, cancel=cancel)
        steps = parse_final_steps(data, files)
        summary = str(data.get("summary", "")).strip() or (
            f"Gemini a verificat tot proiectul: {len(steps)} pași de reparație.")
        return {"summary": summary, "steps": steps,
                "tasks": final_steps_to_tasks(steps)}


    def full_verification(self, goal: str, project_type: str, files: list[str],
                          contents: Optional[dict[str, str]],
                          factory_signals: str = "",
                          cancel: Optional[threading.Event] = None,
                          contracts: Optional[dict[str, dict[str, Any]]] = None,
                          budget: int = FULL_VERIFICATION_BUDGET) -> dict[str, Any]:
        """Designul lui Liviu (PR #63): verificarea completă.

        TOATE fișierele convenției ajung la Gemini cu conținut integral,
        împreună cu erorile/semnalele fabricii; peste buget, apeluri legate
        pe grupuri înrudite, harta completă în fiecare apel. Returnează
        {"ok", "summary", "steps", "tasks", "calls", "files_sent"}; pașii
        R1..Rn se renumerotează peste toate apelurile, duplicatele cad."""
        contents = dict(contents or {})
        groups = group_verification_files(contents, budget)
        all_steps: list[dict[str, str]] = []
        seen: set[tuple[str, str, str]] = set()
        summaries: list[str] = []
        for idx, group in enumerate(groups, 1):
            prompt = build_full_verification_prompt(
                goal, project_type, files, group, idx, len(groups),
                factory_signals=factory_signals, contracts=contracts)
            data = self._json_call(prompt, use_history=False, cancel=cancel)
            summary = str((data or {}).get("summary", "")).strip()
            if summary:
                summaries.append(summary)
            for step in parse_final_steps(data, files):
                key = (step["file"], step["location"].lower(),
                       step["change"].lower())
                if key in seen:
                    continue
                seen.add(key)
                step = dict(step)
                step["id"] = f"R{len(all_steps) + 1}"
                all_steps.append(step)
        files_sent = sorted({rel.split(" (partea ")[0]
                             for group in groups for rel in group})
        summary = " ".join(summaries) or (
            "Verificarea completă: legăturile dintre fișiere sunt corecte."
            if not all_steps else
            f"Verificarea completă a găsit {len(all_steps)} pași de reparație.")
        return {"ok": not all_steps, "summary": summary,
                "steps": all_steps, "tasks": final_steps_to_tasks(all_steps),
                "calls": len(groups), "files_sent": files_sent}

    # ----- hint rapid pentru modelul local (ASK_GEMINI) -------------------- #
    def answer_hint(self, rel: str, question: str, requirements: str, project_type: str,
                    cancel: Optional[threading.Event] = None) -> str:
        """Răspunde scurt și tehnic în engleză la o întrebare punctuală a modelului local."""
        prompt = f"""The local coding model ({local_model_label(getattr(self, 'worker_model', ''))}) is writing `{rel}` ({project_type}) and asks for clarification.

File requirements:
{_clip(requirements, 3000)}

The local model's question:
{_clip(question, 1000)}

Rules:
- Reply in ENGLISH with a short, direct technical hint (max 6 lines).
- Be consistent with the file requirements above. Do NOT invent new class structures.
- Do NOT write the whole file."""
        return self._generate(prompt, json_mode=False, use_history=False, cancel=cancel)

    # ----- escaladare: modelul local blocat pe cod identic ----------------- #
    def escalate_fix(self, rel: str, description: str, requirements: str, current_code: str,
                     issues: str, project_type: str,
                     cancel: Optional[threading.Event] = None,
                     peer_signatures: str = "") -> str:
        """Generează corecția de referință când modelul local se blochează (cod identic sau nicio versiune validă).

        Răspunsul acceptat de parser (parse_escalation_response): fie blocuri
        SEARCH/REPLACE, fie un obiect JSON cu câmpul `content` = fișierul complet corectat."""
        prompt = f"""The local model ({local_model_label(getattr(self, 'worker_model', ''))}) got stuck producing identical code and failed to fix `{rel}` ({project_type}).

Role: {description}
Requirements:
{_clip(requirements, 4000)}

Issues that MUST be fixed:
{_clip(issues, 2500)}

Peer file signatures (GROUND TRUTH for cross-file calls — use ONLY these names/signatures; if the requirements name a peer method absent here, use the real method fulfilling the intent):
{_clip_signature_blocks(peer_signatures, 3500) or "(none)"}
{external_api_facts_for(rel, current_code, requirements, issues)}

Current file content:
```
{_clip_middle(current_code, 18000)}
```

Runtime safety (mandatory in the fix, every language): calls that can fail (network, external processes, IO, library execute) are wrapped in the language's error handling returning Result/error state (try/catch, try/except, checked return codes/stream state, fetch .catch); async work catches errors and shows them; user-triggered async actions show loading and a visible outcome; external engines are initialized and updated on first start before dependent actions activate; search has a visible magnifier button next to the field (plus the IME search action on Android or a form submit on Web) as the main trigger; mutually exclusive sections start with exactly one visible.

Task: Fix the listed issues. Reply in ENGLISH using EXACTLY ONE of these two formats:
(A) SEARCH/REPLACE block(s) that fix the listed issues without rewriting unrelated parts:
<<<<<<< SEARCH
<exact existing lines>
=======
<replacement lines>
>>>>>>> REPLACE
(B) A JSON object with the COMPLETE corrected file content:
{{"status": "FIXED", "file_path": "{rel}", "content": "<complete corrected file content>"}}
Use format (B) when the current file content above is empty, invalid, or the fix requires rewriting most of the file. Use format (A) for small, targeted fixes. Do NOT add prose outside the chosen format."""
        return self._generate(prompt, json_mode=False, use_history=False, cancel=cancel)

# ----- review vizual (Vision) ------------------------------------------ #
    def review_screenshot(self, image_path: Path, app_goal: str,
                          cancel: Optional[threading.Event] = None) -> tuple[str, str]:
        """Analizează captura de ecran de pe telefon și returnează (verdict, observații)."""
        img_bytes = image_path.read_bytes()
        prompt = (
            f"You are a senior Android UI/UX reviewer. Goal of the app: {app_goal}\n"
            "Inspect this screenshot taken on a real Android phone. Check for:\n"
            "1. Crashes, blank screens, or system error dialogs.\n"
            "2. Overlapping text, clipped buttons, or broken layout.\n"
            "3. Clean modern dark/Material 3 appearance.\n"
            "Reply on line 1 with ONLY 'OK' or 'REFA', followed by short concrete notes in Romanian."
        )
        contents = [
            types.Content(
                role="user",
                parts=[
                    types.Part.from_bytes(data=img_bytes, mime_type="image/png"),
                    types.Part.from_text(text=prompt),
                ],
            )
        ]
        config = types.GenerateContentConfig(
            system_instruction="You are a strict Android UI/UX reviewer.",
            temperature=0.2,
        )
        raw = self._call_with_retry(contents, config, cancel)

        lines = raw.splitlines() or ["REFA"]
        first, rest = lines[0], lines[1:]
        verdict = "OK" if "OK" in first.upper() and "REFA" not in first.upper() else "REFA"
        return verdict, "\n".join(rest).strip()

# --------------------------------------------------------------------------- #
# Modelul local — Muncitorul (Ollama, streaming)
# --------------------------------------------------------------------------- #
QWEN_SYSTEM = f"""You are an expert software engineer implementing ONE project file strictly according to its FILE CONTRACT.
Rules (mandatory):
- Implement the requirements R1, R2, ... in order. Do not skip any R#.
- Provide EXACTLY the exports/signatures listed in the contract (same names, parameters, and return types).
{RULE_NO_INVENTED_APIS}
- Respect every constraint in the contract (imports, forbidden libraries, UI paradigm, package names, line limits).
- Keep the file self-contained and complete: no placeholders, no TODO, no "...", no truncated code.
{RULE_COMPLETE_BODIES}
- Do not import modules that are not part of the project or the standard library unless the contract or requirements list them.
{RULE_WIRE_CAPABILITIES}
{RULE_REACHABILITY}
{RULE_EXTERNAL_API}
{RULE_HONEST_DOWNLOAD}
{RULE_PROGRESS_ONCE}
{RULE_ENGLISH_COMMENTS}
- If a previous version and review notes are provided, apply EVERY correction and return the whole corrected file.
- For Python: put executable code under if __name__ == "__main__": in entry files; auxiliary modules must not run loops, GUI, servers, or input() at import time.
- For Android/Web/C++/Java: follow the contract's package, asset names, DOM ids, headers, and class names exactly.
{RULE_RUNTIME_SAFETY}
{RULE_THINKING_PLAN}
{RULE_LIBRARIAN}
{RULE_ALREADY_IMPLEMENTED}
{RULE_SCHOOL}
{RULE_SYMBOL_BODY}
{RULE_NEED_FACT}
{RULE_OWN_TESTS}
{RULE_PURE_LOGIC}
{RULE_EASY_HELP}
{rule_need_file("code")}
{RULE_ASK_GEMINI}
- Output format: return ONLY the complete file code in one fenced code block. No explanations, no markdown prose outside the code block. Never output diffs, SEARCH/REPLACE blocks or partial files.
"""

QWEN_SKELETON_SYSTEM = f"""You are an expert software engineer creating the SKELETON of a large project file.
Rules:
- Output ONLY the complete skeleton code in one fenced code block.
- Include ALL imports, package declarations, class declarations, constants, and EVERY export signature from the FILE CONTRACT with exact names/parameters/return types.
- Give each function/method a minimal syntactically valid placeholder body:
  - Python: raise NotImplementedError("TODO: implement <name>")
  - Kotlin/Java: TODO("implement <name>")
  - C++: throw std::runtime_error("TODO: implement <name>");
  - JS/TS: throw new Error("TODO: implement <name>");
- Do NOT implement business logic yet. Do NOT add extra public exports.
{RULE_NO_INVENTED_APIS}
- The skeleton MUST be syntactically valid and compile/parse cleanly.
{RULE_ENGLISH_COMMENTS}
{rule_need_file("code")}
{RULE_ASK_GEMINI}"""

QWEN_INCREMENT_SYSTEM = f"""You are an expert software engineer IMPLEMENTING exactly ONE assigned symbol in an existing skeleton file — one small piece at a time, like writing one function, finishing it, then looking at the file again before the next.
Rules:
- Implement ONLY the symbol marked CURRENT SYMBOL. Nothing else.
- The prompt lists symbols ALREADY WRITTEN (finished and verified) and symbols STILL TO WRITE. Never rewrite, repeat, or modify an already-written symbol. Never implement a still-to-write symbol early.
- First re-read the CURRENT FILE content in the prompt: see exactly what is already there, then write only the missing piece.
- Output ONLY SEARCH/REPLACE blocks that replace the placeholder body of the CURRENT SYMBOL. If the symbol is missing entirely, insert it with a patch anchored on a neighboring line.
- SEARCH blocks must copy the existing placeholder lines exactly, starting at line start, preserving indentation.
{RULE_PATCH_EXCERPT}
- Do NOT change signatures, imports, or unrelated code. Do NOT output the full file.
{RULE_NO_INVENTED_APIS}
- Keep every requirement R1, R2, ... for the current symbol satisfied.
{RULE_COMPLETE_BODIES}
{RULE_RUNTIME_SAFETY}
{RULE_ENGLISH_COMMENTS}
{RULE_WIRE_CAPABILITIES}
{RULE_REACHABILITY}
{RULE_EXTERNAL_API}
{RULE_HONEST_DOWNLOAD}
{RULE_PROGRESS_ONCE}
{RULE_THINKING_PLAN}
{RULE_LIBRARIAN}
{RULE_ALREADY_IMPLEMENTED}
{RULE_SCHOOL}
{RULE_SYMBOL_BODY}
{RULE_NEED_FACT}
{RULE_OWN_TESTS}
{RULE_PURE_LOGIC}
{RULE_EASY_HELP}
{RULE_NO_EXPLANATIONS}"""

QWEN_XML_SKELETON_SYSTEM = f"""You are an expert Android engineer creating the SKELETON of a large XML layout file.
Rules:
- Output ONLY the complete skeleton XML in one fenced code block.
- The XML MUST be well-formed: one root element, every tag closed, xmlns:android declared on the root.
- Use the root element named in the FILE CONTRACT / requirements (e.g. DrawerLayout); if none is named, use a vertical LinearLayout.
- Include EVERY required view ID from the contract/requirements as a placeholder element with android:id="@+id/<id>", using a sensible element type (Toolbar, TextView, Button, EditText, ProgressBar, NavigationView, containers...).
- Immediately BEFORE each placeholder element, put a section marker comment exactly like: <!-- SECTION: <id> -->
- Keep placeholders minimal: layout_width/layout_height and the id only. Do NOT fill in texts, colors, or detailed styling yet.
- Do NOT reference project resources (@color/, @string/, @dimen/, @style/) unless they appear in the provided context files. Standard Android attributes are fine.
- Do NOT add IDs that are not required. Do NOT output SEARCH/REPLACE blocks or explanations.
{rule_need_file("XML")}"""

QWEN_XML_INCREMENT_SYSTEM = """You are an expert Android engineer FILLING the next assigned section(s) of an existing XML layout skeleton.
Rules:
- Fill ONLY the section(s) listed in the CURRENT BATCH (view IDs). Each section is marked in the file by a comment <!-- SECTION: <id> --> followed by a placeholder element.
- Output ONLY SEARCH/REPLACE blocks that replace the marker comment + placeholder element of the assigned section(s) with the complete, real element(s) for those IDs.
- SEARCH blocks must copy the existing marker + placeholder lines exactly, starting at line start, preserving indentation.
- The result MUST stay well-formed XML: every tag closed, attributes quoted, android:id="@+id/<id>" kept exact for the assigned IDs.
- Use ONLY IDs, resources, and names from the FILE CONTRACT, the context files, and the peer signatures. Do NOT invent @color/@string/@dimen/@style references that are not in the context; prefer standard Android attributes and literal values when unsure.
- Do NOT touch other sections, the root element, or unrelated code. No explanations, no full-file rewrite."""

QWEN_GRADLE_FIX_SYSTEM = f"""You are an expert Android (Kotlin/Gradle/XML) engineer fixing compiler errors in ONE file.
Rules:
- Fix ONLY the listed Gradle/Kotlin/XML errors in this file.
{RULE_PATCH_FORMAT}
{RULE_PATCH_EXACT}
{RULE_PATCH_EXCERPT}
{RULE_THINKING_PLAN}
{RULE_LIBRARIAN}
{RULE_ALREADY_IMPLEMENTED}
- Respect the Android spec exactly: package_name/namespace/applicationId, UI_MODE (COMPOSE vs XML are mutually exclusive), SDK and pinned versions. Never change the package name.
- Use ONLY symbols from the FILE CONTRACT, context, peer signatures, and Android spec.
- No explanations, no full-file rewrite."""

_FENCE_RE = re.compile(r"```[ \t]*[\w+#.\-]*[ \t]*\n(.*?)```", re.S)

_LONE_MARKER_WORDS = {"REPLACE", "SEARCH"}


def _is_lone_marker_line(line: str) -> bool:
    """Linie întreagă care e doar un marcaj de patch (rest de SEARCH/REPLACE rătăcit în cod).

    Doar linia întreagă (după strip) egală cu marcajul contează: o linie de cod
    legitimă nu e niciodată doar „REPLACE"; cuvintele în interiorul codului sau
    al șirurilor (ex. `x = "REPLACE"`, `REPLACE = {}`) nu sunt marcaje."""
    stripped = line.strip()
    if not stripped:
        return False
    if stripped in _LONE_MARKER_WORDS:
        return True
    if stripped.startswith(("<<<<<<<", ">>>>>>>", "|||||||")):
        return True
    return len(stripped) >= 7 and stripped.strip("=") == ""


def sanitize_code_output(code: str, rel: str = "") -> str:
    """Curăță reziduuri conversaționale și normalizări de final de linie fără a atinge indentarea."""
    text = code.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not rel.endswith(".md"):
        if lines and lines[0].lstrip().startswith("```"):
            lines.pop(0)
        if lines and lines[-1].strip() == "```":
            lines.pop()
        # Cuvintele rătăcite SEARCH/REPLACE pe linie întreagă se elimină, ca
        # până acum. Marcajele structurale (<<<<<<<, >>>>>>>, ||||||| și
        # separatorul ======= dintr-un bloc de conflict) NU se mai șterg:
        # ștergerea lor ar lipi cele două jumătăți ale patch-ului într-un
        # fișier corupt care pare curat. Ele rămân, iar sanity_problem
        # respinge candidatul cu motivul înregistrat (cazul LibraryManager,
        # 2026-12-20: marcaje de diff salvate ca fișier „terminat").
        has_structural = any(
            ln.strip().startswith(("<<<<<<<", ">>>>>>>", "|||||||")) for ln in lines)

        def _stray_word(line: str) -> bool:
            stripped = line.strip()
            if stripped in _LONE_MARKER_WORDS:
                return True
            return (not has_structural and len(stripped) >= 7
                    and stripped.strip("=") == "")

        lines = [ln for ln in lines if not _stray_word(ln)]
    cleaned = "\n".join(line.rstrip(" \t") for line in lines)
    return (cleaned + "\n") if cleaned else ""


def extract_code(text: str, rel: str = "") -> str:
    """Extrage curat codul dintr-un răspuns al modelului local (tolerant la fence-uri lipsă sau neterminate)."""
    text = text.replace("\r\n", "\n").strip("\n")
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.split("\n")[1:]
        while lines and lines[-1].strip() == "":
            lines.pop()
        if lines and lines[-1].strip().startswith("```"):
            lines.pop()
        code = "\n".join(lines)
    else:
        blocks = _FENCE_RE.findall(text)
        if blocks:
            code = max(blocks, key=len)
        elif "```" in text:
            rest = text[text.find("```") + 3:]
            newline = rest.find("\n")
            code = rest[newline + 1:] if newline != -1 else ""
        else:
            code = text
    return sanitize_code_output(code, rel)

QWEN_EDIT_SYSTEM = f"""You are an expert software engineer EDITING one existing file strictly according to its FILE CONTRACT and the FIX list.
Rules (mandatory):
- Apply ONLY the listed fixes. Do not refactor unrelated code, rename symbols, or change public signatures unless a fix explicitly requires it.
- Keep every requirement R1, R2, ... satisfied after your edit, and keep all contract exports/signatures exact.
{RULE_NO_INVENTED_APIS}
{RULE_RUNTIME_SAFETY}
{RULE_ENGLISH_COMMENTS}
{RULE_PATCH_FORMAT}
{RULE_WIRE_CAPABILITIES}
{RULE_REACHABILITY}
{RULE_EXTERNAL_API}
{RULE_HONEST_DOWNLOAD}
{RULE_PROGRESS_ONCE}
{RULE_PATCH_EXACT}
{RULE_PATCH_EXCERPT}
{RULE_THINKING_PLAN}
{RULE_LIBRARIAN}
{RULE_ALREADY_IMPLEMENTED}
{RULE_SCHOOL}
{RULE_SYMBOL_BODY}
{RULE_NEED_FACT}
{RULE_OWN_TESTS}
{RULE_PURE_LOGIC}
{RULE_EASY_HELP}
{rule_need_file("SEARCH/REPLACE blocks")}
{RULE_ASK_GEMINI}
- No explanations, no full-file rewrite, no markdown prose outside SEARCH/REPLACE blocks.
"""

_PATCH_RE = re.compile(
    r"<<<<<<< SEARCH\s*\n(.*?)\n=======\s*\n(.*?)\n>>>>>>> REPLACE",
    re.S,
)

EDIT_MODE_MIN_LINES = 40  # patch ca regulă pentru orice fișier non-trivial; sub prag, modelul local rescrie tot fișierul

class PatchError(Exception):
    """Patch SEARCH/REPLACE invalid sau periculos."""


class PatchMismatchError(PatchError):
    """SEARCH-ul nu se potrivește (unic) cu fișierul curent — modelul a ghicit textul.

    Cazul real (WizMusic, 2026-12-21): gpt-oss a scris în gândire „We don't
    have full file. But we can guess onCreate..." și a produs blocuri SEARCH
    ghicite. Nepotrivirea nu e o eroare de format: se repară arătându-i
    modelului excerptul exact al zonei vizate și cerându-i o singură
    reîncercare, înainte ca încercarea să conteze ca eșuată (PR #33).
    `kind` e "mismatch" (negăsit) sau "ambiguous" (găsit de mai multe ori);
    `search_block` e textul SEARCH eșuat, pentru găsirea zonei celei mai
    apropiate din fișier."""

    def __init__(self, message: str, search_block: str = "", kind: str = "mismatch"):
        super().__init__(message)
        self.search_block = search_block
        self.kind = kind


class IdenticalCodeError(AgentError):
    """Muncitorul a returnat cod identic cu versiunea anterioară — necesită escaladare."""


def use_patch_mode(previous_code: Optional[str]) -> bool:
    return bool(previous_code and previous_code.strip()
                and len(previous_code.splitlines()) >= EDIT_MODE_MIN_LINES)


def _find_lines_tolerant(orig_lines: list[str], search_lines: list[str]) -> Optional[tuple[int, int]]:
    """Caută `search_lines` în `orig_lines` ignorând DOAR trailing whitespace, păstrând indentarea exactă.
    Returnează (start_idx, end_idx) dacă există o potrivire unică, altfel None."""
    if not search_lines:
        return None
    norm_search = [ln.rstrip(" \t") for ln in search_lines]
    n = len(norm_search)
    matches: list[int] = []
    for i in range(len(orig_lines) - n + 1):
        window = [orig_lines[j].rstrip(" \t") for j in range(i, i + n)]
        if window == norm_search:
            matches.append(i)
    if len(matches) == 1:
        return matches[0], matches[0] + n
    return None


# gpt-oss scrie uneori doar „@@" fără numere de linii; acceptăm ambele forme.
_DIFF_HUNK_RE = re.compile(r"^@@(?:[ \t].*)?$", re.M)

def _diff_to_patches(raw: str) -> list[tuple[str, str]]:
    """Traduce un răspuns în format unified diff în perechi SEARCH/REPLACE.

    Unele modele răspund la editări cu diff-uri (`@@`, linii +/-)
    în loc de blocuri SEARCH/REPLACE. Fiecare hunk devine o pereche:
    SEARCH = liniile de context + liniile `-`, REPLACE = context + `+`.
    Perechile trec apoi prin aceeași aplicare tolerantă ca patch-urile
    native, deci siguranța (potrivire unică, fără ștergeri masive) rămâne.
    """
    text = raw.replace("\r\n", "\n")
    if "```" in text:
        blocks = _FENCE_RE.findall(text)
        diff_blocks = [b for b in blocks if _DIFF_HUNK_RE.search(b)]
        if diff_blocks:
            # Modelul poate trimite mai multe blocuri ```diff (câte unul per
            # simbol); le lipim pe toate, nu doar pe cel mai mare.
            text = "\n".join(diff_blocks)
    if not _DIFF_HUNK_RE.search(text):
        return []
    patches: list[tuple[str, str]] = []
    search_lines: list[str] = []
    replace_lines: list[str] = []
    in_hunk = False

    def flush() -> None:
        if search_lines or replace_lines:
            search = "\n".join(search_lines)
            replace = "\n".join(replace_lines)
            if search.strip() and search != replace:
                patches.append((search, replace))

    for line in text.split("\n"):
        if _DIFF_HUNK_RE.match(line):
            flush()
            search_lines, replace_lines = [], []
            in_hunk = True
            continue
        if not in_hunk:
            continue  # antete ---/+++ și proză înainte de primul hunk
        if line.startswith("\\"):
            continue  # „\ No newline at end of file"
        if line.startswith("+") and not line.startswith("+++"):
            replace_lines.append(line[1:])
        elif line.startswith("-") and not line.startswith("---"):
            search_lines.append(line[1:])
        elif line.startswith(" "):
            search_lines.append(line[1:])
            replace_lines.append(line[1:])
        elif line == "":
            search_lines.append("")
            replace_lines.append("")
        else:
            # Linie străină de diff: hunk-ul s-a terminat.
            flush()
            search_lines, replace_lines = [], []
            in_hunk = False
    flush()
    return list(dict.fromkeys(patches))

_COLON_MARKER_RE = re.compile(r"^[ \t]*(SEARCH|REPLACE|BODY)[ \t]*:[ \t]*(.*)$")


def _colon_patches(raw: str) -> list[tuple[str, str]]:
    """Dialectul cu două puncte: secțiuni `SEARCH:` / `REPLACE:` pe linii proprii.

    Cazul real (jurnalul lui Liviu, 2026-12-25, storage.py): muncitorul a
    răspuns incrementului cu „SEARCH:\\n    raise NotImplementedError(...)”
    în loc de blocul <<<<<<< SEARCH. Parserul vechi nu recunoștea dialectul,
    candidatul ajungea întreg la verificarea de sintaxă și fiecare simbol
    era respins cu „SyntaxError linia 1: SEARCH:”, de 3 ori identic.
    Secțiunile se traduc în perechi SEARCH/REPLACE și trec prin aceeași
    aplicare sigură (potrivire unică, fără ștergeri masive)."""
    text = raw.replace("\r\n", "\n")
    if "```" in text:
        blocks = _FENCE_RE.findall(text)
        colon_blocks = [b for b in blocks
                        if any(_COLON_MARKER_RE.match(ln) for ln in b.split("\n"))]
        if colon_blocks:
            text = "\n".join(colon_blocks)
    patches: list[tuple[str, str]] = []
    section: Optional[str] = None
    search_lines: list[str] = []
    replace_lines: list[str] = []
    saw_replace = False

    def flush() -> None:
        if search_lines or replace_lines:
            search = "\n".join(search_lines).strip("\n")
            replace = "\n".join(replace_lines).strip("\n")
            # Fără secțiune REPLACE nu e patch, e răspuns incomplet (cazul
            # din jurnal) — apelantul îl respinge cu cauză, nu șterge stub-ul.
            if search.strip() and saw_replace:
                patches.append((search, replace))

    for line in text.split("\n"):
        match = _COLON_MARKER_RE.match(line)
        if match and match.group(1) in ("SEARCH", "REPLACE"):
            kind, rest = match.group(1), match.group(2)
            if kind == "SEARCH":
                flush()
                search_lines, replace_lines = [], []
                saw_replace = False
            else:
                saw_replace = True
            section = kind
            if rest.strip():
                (search_lines if kind == "SEARCH" else replace_lines).append(rest)
            continue
        if section == "SEARCH":
            search_lines.append(line)
        elif section == "REPLACE":
            replace_lines.append(line)
    flush()
    return list(dict.fromkeys(patches))


def _has_colon_marker(raw: str) -> bool:
    return any(_COLON_MARKER_RE.match(ln)
               for ln in raw.replace("\r\n", "\n").split("\n"))


def apply_patches(original: str, raw: str, rel: str = "") -> str:
    norm_raw = raw.replace("\r\n", "\n")
    patches = list(dict.fromkeys(_PATCH_RE.findall(norm_raw)))  # dedup bucla
    if not patches:
        # Markere de patch prezente dar neparsabile: patch malformat, nu cădem tăcut pe extract_code.
        if any(m in norm_raw for m in ("<<<<<<< SEARCH", ">>>>>>> REPLACE", "=======")):
            raise PatchError("markere SEARCH/REPLACE malformate sau incomplete")
        # BODY: nume + corpul singur — îmbinare deterministă sub semnătura
        # existentă, pe orice cale (nu doar write_file). Marcajul nu ajunge
        # niciodată în fișier.
        symbol_body = parse_symbol_body(extract_code(raw, rel=rel)) or parse_symbol_body(norm_raw.strip())
        if symbol_body:
            spliced = apply_symbol_body(original, rel, symbol_body[0], symbol_body[1])
            if spliced is None:
                raise PatchError(
                    f"BODY: simbolul `{symbol_body[0]}` nu există în fișierul curent; "
                    "răspunde cu blocuri SEARCH/REPLACE complete")
            return sanitize_code_output(spliced, rel)
        # Dialectul cu două puncte (SEARCH:/REPLACE:) — aceeași cale sigură.
        patches = _colon_patches(norm_raw)
        if not patches and _has_colon_marker(norm_raw):
            raise PatchError(
                "marcaje SEARCH:/REPLACE:/BODY: incomplete (lipsește secțiunea "
                "REPLACE sau corpul); răspunde cu blocuri complete "
                "<<<<<<< SEARCH / ======= / >>>>>>> REPLACE")
        if not patches:
            # Dialect diff (gpt-oss): traducem hunk-urile în SEARCH/REPLACE și
            # le aplicăm prin aceeași cale tolerantă; fără hunk-uri, cod complet.
            patches = _diff_to_patches(norm_raw)
        if not patches:
            return extract_code(raw, rel)

    updated = original.replace("\r\n", "\n")
    for i, (search_block, replace_block) in enumerate(patches, 1):
        if not search_block.strip():
            raise PatchError(f"blocul {i}: SEARCH gol")
        # Un marcaj rătăcit (linie întreagă „REPLACE"/„SEARCH"/„=======") în textul de
        # înlocuire e un patch malformat: îl respingem precis, nu-l lăsăm să strice fișierul.
        for rline in replace_block.split("\n"):
            if _is_lone_marker_line(rline) or _COLON_MARKER_RE.match(rline):
                raise PatchError(
                    f"blocul {i}: REPLACE conține un marcaj de patch rătăcit ({rline.strip()[:20]!r})")

        # 1. Potrivire exactă la început de linie (preferată; evită potriviri în mijlocul unei linii)
        exact_starts = [
            i for i in range(len(updated))
            if updated.startswith(search_block, i) and (i == 0 or updated[i - 1] == "\n")
        ]
        if len(exact_starts) > 1:
            raise PatchMismatchError(
                f"blocul {i}: SEARCH ambiguu (apare de mai multe ori)",
                search_block=search_block, kind="ambiguous")
        if len(exact_starts) == 1:
            start = exact_starts[0]
            updated = updated[:start] + replace_block + updated[start + len(search_block):]
            continue

        # 2. Potrivire tolerantă la trailing whitespace (indentarea Python rămâne intactă)
        orig_lines = updated.split("\n")
        search_lines = search_block.split("\n")
        span = _find_lines_tolerant(orig_lines, search_lines)
        if span is not None:
            start, end = span
            orig_lines[start:end] = replace_block.split("\n")
            updated = "\n".join(orig_lines)
            continue

        raise PatchMismatchError(
            f"blocul {i} nu se potrivește unic cu fișierul",
            search_block=search_block, kind="mismatch")

    if len(original) > 400 and len(updated.strip()) < 0.5 * len(original.strip()):
        raise PatchError("patch-ul șterge peste jumătate din fișier")
    return sanitize_code_output(updated, rel)

def _strip_comments_and_strings(code: str) -> str:
    """Înlocuiește comentariile și șirurile cu spații (păstrează liniile).

    Verificările locale care caută apeluri (ex. TODO()) nu trebuie să
    semnaleze mențiuni din comentarii sau din textul șirurilor."""
    out: list[str] = []
    i, n = 0, len(code)
    state = "code"
    while i < n:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < n else ""
        if state == "code":
            if ch == "/" and nxt == "/":
                state = "line_comment"
                out.append("  ")
                i += 2
                continue
            if ch == "/" and nxt == "*":
                state = "block_comment"
                out.append("  ")
                i += 2
                continue
            if ch == '"':
                if code[i:i + 3] == '"""':
                    state = "raw_string"
                    out.append("   ")
                    i += 3
                    continue
                state = "string"
                out.append(" ")
                i += 1
                continue
            if ch == "'":
                state = "char"
                out.append(" ")
                i += 1
                continue
            out.append(ch)
            i += 1
            continue
        if state == "line_comment":
            if ch == "\n":
                state = "code"
                out.append("\n")
            else:
                out.append(" ")
            i += 1
            continue
        if state == "block_comment":
            if ch == "*" and nxt == "/":
                state = "code"
                out.append("  ")
                i += 2
                continue
            out.append("\n" if ch == "\n" else " ")
            i += 1
            continue
        if state == "raw_string":
            if code[i:i + 3] == '"""':
                state = "code"
                out.append("   ")
                i += 3
                continue
            out.append("\n" if ch == "\n" else " ")
            i += 1
            continue
        # string / char: escape-ul consumă caracterul următor
        if ch == "\\":
            out.append("  ")
            i += 2
            continue
        if (state == "string" and ch == '"') or (state == "char" and ch == "'"):
            state = "code"
            out.append(" ")
            i += 1
            continue
        out.append("\n" if ch == "\n" else " ")
        i += 1
    return "".join(out)


def _todo_call_problem(code: str, rel: str) -> Optional[str]:
    """Apelul TODO() crapă la rulare (NotImplementedError); comentariul TODO nu.

    Cazul real (WizMusic MainActivity, 2026-12-19): 4 comentarii TODO marcau
    locuri moarte, dar nu crăpau aplicația. Verificarea pică doar pe apel."""
    if not rel.endswith((".kt", ".java", ".kts")):
        return None
    stripped = _strip_comments_and_strings(code)
    match = re.search(r"\bTODO\s*\(", stripped)
    if not match:
        return None
    line_no = stripped.count("\n", 0, match.start()) + 1
    return (f"{rel} conține un apel TODO() la linia {line_no}, care crapă aplicația "
            "la rulare (NotImplementedError). Implementează logica reală în locul "
            "apelului; un comentariu // TODO e permis, apelul nu.")


#: Apeluri externe care pot arunca excepții la rulare (listă mică, documentată):
#: execute de bibliotecă/procese, rețea HTTP, citiri de fișiere de pe disc.
_RISKY_EXTERNAL_CALLS = (
    ".execute(", "openConnection(", ".readBytes(", ".readText(",
    "ProcessBuilder", ".exec(", "Socket(", "HttpURLConnection",
    "Files.readAllBytes", "Files.readString",
)


def _kt_brace_block(code: str, open_idx: int) -> str:
    """Conținutul blocului dintre acolada de la open_idx și perechea ei."""
    depth = 0
    for i in range(open_idx, len(code)):
        if code[i] == "{":
            depth += 1
        elif code[i] == "}":
            depth -= 1
            if depth == 0:
                return code[open_idx + 1:i]
    return code[open_idx + 1:]


def _kt_functions(code: str) -> list[dict]:
    """Funcțiile Kotlin din fișier: nume, suspend?, corp (aproximare pe acolade)."""
    funcs: list[dict] = []
    starts = [m for m in re.finditer(r"(suspend\s+)?fun\s+(\w+)\s*\(", code)]
    for idx, m in enumerate(starts):
        # închiderea parantezei parametrilor
        depth = 0
        close = m.end() - 1
        for i in range(m.end() - 1, len(code)):
            if code[i] == "(":
                depth += 1
            elif code[i] == ")":
                depth -= 1
                if depth == 0:
                    close = i
                    break
        brace = code.find("{", close)
        next_start = starts[idx + 1].start() if idx + 1 < len(starts) else len(code)
        if brace != -1 and brace < next_start:
            body = _kt_brace_block(code, brace)
        else:
            body = code[close:next_start]
        funcs.append({"name": m.group(2), "suspend": bool(m.group(1)),
                      "body": body, "start": m.start()})
    return funcs


def _kt_protected(body: str) -> bool:
    return bool(re.search(r"\btry\b", body)) or "runCatching" in body


def _kt_call_protected(body: str, call: str) -> bool:
    """Apelul riscant e în interiorul unui bloc try/runCatching?

    Un try care învelește altceva (cazul real: searchSongs avea try doar
    pe parsarea JSON, nu pe YoutubeDL.execute) nu protejează apelul."""
    idx = body.find(call)
    if idx == -1:
        return True
    for m in re.finditer(r"\btry\s*\{|runCatching\s*\{", body):
        block = _kt_brace_block(body, m.end() - 1)
        start = m.end()
        if start <= idx < start + len(block):
            return True
    return False


def _kt_result_handled(body: str) -> bool:
    """Rezultatul e tratat vizibil: Result (isSuccess/getOrDefault/...) sau
    rezultat nulabil verificat explicit (!= null / == null, cazul real
    downloadSong -> File? cu stare Error la null)."""
    return any(tok in body for tok in
               (".isSuccess", ".isFailure", "onFailure", "onSuccess",
                ".fold(", "getOrElse", "getOrNull", "getOrDefault",
                "exceptionOrNull", "!= null", "== null"))


def _kt_runtime_safety_problems(code: str, rel: str = "") -> list[str]:
    """Plasă anti-crash + feedback vizibil pentru cod Kotlin (cazul WizMusic).

    Cazul real (2026-12-20, test pe telefon): YtdlManager.searchSongs chema
    YoutubeDL.execute fără try/catch, iar MainActivity.performSearch rula
    în lifecycleScope.launch fără prinderea excepției — motorul yt-dlp vechi
    a aruncat YoutubeDLException și aplicația s-a închis; căutarea nu avea
    indicator de încărcare, mesaj de eroare și nici buton de căutare.

    Verificări conservatoare, cu problema numită în română:
    (i) funcție suspend care cheamă un API extern ce poate arunca
        (_RISKY_EXTERNAL_CALLS) fără try/catch/runCatching în corp;
    (ii) bloc launch (lifecycleScope/viewModelScope/GlobalScope) care
        ajunge la un apel suspend din alt fișier al proiectului (direct
        sau printr-o funcție suspend din același fișier, un nivel) fără
        try/catch în bloc, fără CoroutineExceptionHandler în fișier și
        fără tratarea vizibilă a unui Result;
    (iii) căutare declanșată doar la tastare (TextWatcher) fără
        declanșator explicit: nici buton de căutare (lupă) cu click care
        pornește căutarea, nici acțiune IME de căutare.
    Apelurile pur locale (fără receptor din importurile proiectului și
    fără API riscant) nu se semnalează."""
    if not code:
        return []
    name = rel or "Fișierul"
    stripped = _strip_comments_and_strings(code)
    problems: list[str] = []

    pkg_match = re.search(r"^\s*package\s+([\w.]+)", stripped, re.M)
    pkg_root = ".".join((pkg_match.group(1).split(".")[:2])) if pkg_match else ""
    project_types: set[str] = set()
    for imp in re.findall(r"^\s*import\s+([\w.]+)", stripped, re.M):
        if pkg_root and imp.startswith(pkg_root + "."):
            project_types.add(imp.rsplit(".", 1)[-1])
    declared_types = set(re.findall(r"\b(?:class|object|interface)\s+(\w+)", stripped))
    project_types -= declared_types

    def cross_file_call(body: str) -> Optional[str]:
        for recv, meth in re.findall(r"\b([A-Z]\w*)\.(\w+)\s*\(", body):
            if recv in project_types:
                return f"{recv}.{meth}"
        return None

    def risky_call(body: str) -> Optional[str]:
        for call in _RISKY_EXTERNAL_CALLS:
            if call in body:
                return call
        return None

    funcs = _kt_functions(stripped)
    suspend_by_name = {f["name"]: f for f in funcs if f["suspend"]}

    # (i) suspend + API riscant fără try/catch
    for f in funcs:
        if not f["suspend"]:
            continue
        call = risky_call(f["body"])
        if call and not _kt_call_protected(f["body"], call):
            problems.append(
                f"{name}: funcția suspend {f['name']} cheamă {call} fără "
                "try/catch — o excepție (rețea, motor extern, IO) ar scăpa "
                "neprinsă și ar închide aplicația. Învelește apelul în "
                "try/catch (sau runCatching) și întoarce Result/stare de "
                "eroare, niciodată excepție spre UI.")

    # (ii) launch fără prindere spre apel suspend din alt fișier
    has_handler = "CoroutineExceptionHandler" in stripped
    for m in re.finditer(r"\blaunch\s*(?:\([^)]*\))?\s*\{", stripped):
        block = _kt_brace_block(stripped, m.end() - 1)
        if _kt_protected(block) or has_handler or _kt_result_handled(block):
            continue
        reached = cross_file_call(block) or risky_call(block)
        if not reached:
            for called in re.findall(r"\b(\w+)\s*\(", block):
                callee = suspend_by_name.get(called)
                if (callee and not _kt_protected(callee["body"])
                        and not _kt_result_handled(callee["body"])):
                    reached = cross_file_call(callee["body"]) or risky_call(callee["body"])
                    if reached:
                        reached = f"{called} → {reached}"
                        break
        if reached:
            line_no = stripped.count("\n", 0, m.start()) + 1
            problems.append(
                f"{name}: blocul launch de la linia {line_no} ajunge la "
                f"{reached} fără try/catch și fără CoroutineExceptionHandler "
                "— o excepție ar închide aplicația. Prinde eroarea în "
                "coroutină și arată-o utilizatorului (mesaj/stare de "
                "eroare), cu indicator de încărcare cât durează operația.")

    # (iii) căutare doar la tastare, fără declanșator explicit
    has_watcher = any(tok in stripped for tok in
                      ("addTextChangedListener", "doAfterTextChanged", "TextWatcher"))
    if has_watcher:
        search_fns = {f["name"] for f in funcs
                      if re.search(r"(?i)search|caut", f["name"])}
        cross_search = bool(re.search(r"\b[A-Z]\w*\.\w*(?i:search|caut)\w*\s*\(", stripped))
        if search_fns or cross_search:
            has_ime = ("IME_ACTION_SEARCH" in stripped
                       or "setOnEditorActionListener" in stripped)
            has_button = False
            for cm in re.finditer(r"setOnClickListener\s*\{", stripped):
                click_block = _kt_brace_block(stripped, cm.end() - 1)
                if (any(re.search(rf"\b{re.escape(fn)}\s*\(", click_block)
                        for fn in search_fns)
                        or re.search(r"\b[A-Z]\w*\.\w*(?i:search|caut)\w*\s*\(", click_block)):
                    has_button = True
                    break
            if not has_ime and not has_button:
                problems.append(
                    f"{name}: căutarea pornește doar la tastare "
                    "(TextWatcher/debounce), fără declanșator explicit "
                    "vizibil. Adaugă un buton de căutare (lupă) lângă "
                    "câmp — utilizatorul scrie, apasă lupa, căutarea "
                    "pornește — plus acțiunea IME de căutare pe "
                    "tastatură; debounce-ul rămâne doar supliment.")
    return problems


# --------------------------------------------------------------------------- #
# Plasele anti-crash + feedback vizibil, generalizate pe limbaje (PR #31).
# Aceleași trei principii ca la Kotlin/Android (PR #29): (1) operațiile
# eșuate nu închid aplicația — erorile se prind; (2) utilizatorul vede ce
# se întâmplă — încărcare/rezultat/eroare, declanșatoare explicite;
# (3) succesul se raportează cinstit (fișierul real verificat). Tiparele
# sunt conservatoare: semnalăm doar forme clare, cu problema numită în
# română; ce nu putem dovedi textual rămâne treaba checklist-ului de
# review (mai ales la C++, unde analiza textuală e cea mai slabă).
# --------------------------------------------------------------------------- #

def _py_try_ranges(lines: list[str]) -> list[tuple[int, int]]:
    """Intervalele [start, end) ale blocurilor try dintr-un corp Python."""
    ranges: list[tuple[int, int]] = []
    for i, line in enumerate(lines):
        m = re.match(r"^(\s*)try\s*:", line)
        if not m:
            continue
        base = len(m.group(1))
        end = len(lines)
        for j in range(i + 1, len(lines)):
            if lines[j].strip() and (len(lines[j]) - len(lines[j].lstrip(" "))) <= base:
                end = j
                break
        ranges.append((i, end))
    return ranges


def _py_in_ranges(ranges: list[tuple[int, int]], idx: int) -> bool:
    return any(start <= idx < end for start, end in ranges)


_PY_RISKY_RES = (
    (re.compile(r"\bsubprocess\.(?:run|check_output|check_call|Popen|call)\s*\("),
     "subprocess"),
    (re.compile(r"\brequests\.(?:get|post|put|delete|head|request)\s*\("),
     "requests"),
    (re.compile(r"\burlopen\s*\("), "urlopen"),
    (re.compile(r"\burlretrieve\s*\("), "urlretrieve"),
)


def _py_runtime_safety_problems(code: str, rel: str) -> list[str]:
    """Plasă anti-crash pentru Python: apeluri riscante în afara try-ului,
    thread-uri/task-uri fără prindere, scrieri raportate fără verificare."""
    name = rel or "Fișierul"
    stripped = _strip_comments_and_strings(code)
    problems: list[str] = []
    bodies = _function_bodies(stripped, rel)
    orig_bodies = {n: b for n, b, _s in _function_bodies(code, rel)}
    func_bodies = {n: b for n, b, _s in bodies}

    for fname, body, start_line in bodies:
        lines = body.split("\n")
        tries = _py_try_ranges(lines)
        orig_lines = orig_bodies.get(fname, body).split("\n")
        # (a) apeluri riscante în afara blocului try
        for idx, line in enumerate(lines):
            for pattern, label in _PY_RISKY_RES:
                if pattern.search(line) and not _py_in_ranges(tries, idx):
                    problems.append(
                        f"{name}: funcția {fname} (linia {start_line + idx}) "
                        f"cheamă {label} în afara unui bloc try/except — o "
                        "eroare (proces lipsă, rețea căzută) ar scăpa "
                        "neprinsă și ar închide aplicația. Învelește apelul "
                        "în try/except și întoarce o stare de eroare "
                        "explicită, arătată utilizatorului.")
                    break
        # (a2) open() pentru scriere fără with și fără try
        for idx, line in enumerate(orig_lines):
            if idx >= len(lines):
                break
            if re.search(r"\bopen\s*\([^)]*['\"][wa]b?['\"]", line):
                in_with = bool(re.match(r"^\s*with\b", line)) or any(
                    re.match(r"^\s*with\b", lines[k])
                    for k in range(max(0, idx - 3), idx + 1))
                if not in_with and not _py_in_ranges(tries, idx):
                    problems.append(
                        f"{name}: funcția {fname} (linia {start_line + idx}) "
                        "deschide un fișier pentru scriere cu open() fără "
                        "`with` și fără try/except — o eroare de scriere "
                        "scapă neprinsă și fișierul poate rămâne deschis. "
                        "Folosește `with open(...)` în try/except.")
        # (c) scriere raportată ca succes fără verificarea fișierului
        has_write = bool(re.search(
            r"\.write_text\s*\(|\.write_bytes\s*\(|json\.dump\s*\(|"
            r"\bopen\s*\([^)]*['\"][wa]b?['\"]", orig_bodies.get(fname, body)))
        returns_value = bool(re.search(
            r"^\s*return\s+(?!None\b|False\b)\S", body, re.M))
        has_verify = bool(re.search(
            r"\.exists\s*\(|\.is_file\s*\(|os\.path\.(?:exists|isfile|getsize)|"
            r"\.stat\s*\(", body))
        if has_write and returns_value and not has_verify:
            problems.append(
                f"{name}: funcția {fname} scrie un fișier și raportează "
                "succes fără să verifice că fișierul rezultat există pe "
                "disc (exists/is_file/getsize după scriere). Succesul se "
                "raportează pe fișierul real verificat, nu pe presupunere.")

    # (b) thread-uri / task-uri asyncio fără prinderea excepțiilor
    has_done_cb = "add_done_callback" in stripped
    for m in re.finditer(r"\bThread\s*\(\s*target\s*=\s*(\w+)", stripped):
        target = m.group(1)
        tbody = func_bodies.get(target, "")
        if tbody and not re.search(r"^\s*try\s*:", tbody, re.M):
            line_no = stripped.count("\n", 0, m.start()) + 1
            problems.append(
                f"{name}: thread-ul de la linia {line_no} rulează "
                f"{target} fără try/except în țintă — o excepție în thread "
                "moare în tăcere sau închide aplicația. Prinde eroarea în "
                "funcția țintă și raporteaz-o vizibil (stare/mesaj).")
    if not has_done_cb:
        for m in re.finditer(r"\bcreate_task\s*\(\s*(\w+)\s*\(", stripped):
            target = m.group(1)
            tbody = func_bodies.get(target, "")
            if tbody and not re.search(r"^\s*try\s*:", tbody, re.M):
                line_no = stripped.count("\n", 0, m.start()) + 1
                problems.append(
                    f"{name}: task-ul asyncio de la linia {line_no} "
                    f"({target}) nu prinde excepțiile și nu are "
                    "add_done_callback — eroarea task-ului se pierde. "
                    "Prinde eroarea în coroutină sau înregistrează un "
                    "callback care o raportează vizibil.")
    return problems


_JAVA_RISKY_RES = (
    (re.compile(r"\bProcessBuilder\b"), "ProcessBuilder"),
    (re.compile(r"\.exec\s*\("), "exec"),
    (re.compile(r"\bopenConnection\s*\("), "openConnection"),
    (re.compile(r"\bFiles\.(?:write|writeString|readAllBytes|readString|copy)\s*\("),
     "Files"),
    (re.compile(r"\bnew\s+Socket\s*\("), "Socket"),
)


def _brace_try_ranges(body: str) -> list[tuple[int, int]]:
    """Intervalele [start, end) ale blocurilor try { } dintr-un corp cu acolade."""
    ranges: list[tuple[int, int]] = []
    for m in re.finditer(r"\btry\s*(?:\([^)]*\))?\s*\{", body):
        block = _kt_brace_block(body, m.end() - 1)
        ranges.append((m.end(), m.end() + len(block)))
    return ranges


def _java_runtime_safety_problems(code: str, rel: str) -> list[str]:
    """Plasă anti-crash pentru Java: apeluri riscante în afara try-ului,
    thread-uri fără prindere, Future neverificat, fișier presupus."""
    name = rel or "Fișierul"
    stripped = _strip_comments_and_strings(code)
    problems: list[str] = []
    has_handler = "UncaughtExceptionHandler" in stripped
    for fname, body, start_line in _function_bodies(stripped, rel):
        tries = _brace_try_ranges(body)
        for pattern, label in _JAVA_RISKY_RES:
            m = pattern.search(body)
            if m and not any(s <= m.start() < e for s, e in tries):
                line_no = start_line + body.count("\n", 0, m.start())
                problems.append(
                    f"{name}: metoda {fname} (linia {line_no}) cheamă "
                    f"{label} în afara unui bloc try/catch — o excepție "
                    "(proces, rețea, IO) ar scăpa neprinsă. Învelește "
                    "apelul în try/catch și întoarce o stare de eroare "
                    "explicită, arătată utilizatorului.")
        # Future neverificat: submit fără get în aceeași metodă
        if re.search(r"\.submit\s*\(", body) and not re.search(r"\.get\s*\(", body):
            problems.append(
                f"{name}: metoda {fname} trimite un task cu submit() dar "
                "nu verifică niciodată Future-ul cu get() — excepția "
                "task-ului se pierde în tăcere. Verifică rezultatul și "
                "raportează eroarea vizibil.")
        # Fișier presupus după operație externă, fără exists()
        if (re.search(r"\breturn\s+new\s+File\s*\(", body)
                and not re.search(r"\.exists\s*\(", body)
                and any(p.search(body) for p, _l in _JAVA_RISKY_RES)):
            problems.append(
                f"{name}: metoda {fname} întoarce un File presupus după "
                "o operație externă, fără verificare .exists() — "
                "succesul trebuie raportat pe fișierul real găsit pe "
                "disc, cu extensia lui reală.")
    # Thread-uri fără prindere în corpul Runnable/lambda
    if not has_handler:
        for m in re.finditer(r"\bnew\s+Thread\s*\(", stripped):
            window = stripped[m.start():m.start() + 1200]
            brace = window.find("{")
            if brace == -1:
                continue
            block = _kt_brace_block(window, brace)
            if not re.search(r"\btry\b", block):
                line_no = stripped.count("\n", 0, m.start()) + 1
                problems.append(
                    f"{name}: thread-ul de la linia {line_no} rulează "
                    "fără try/catch în corp — o excepție moare în tăcere. "
                    "Prinde eroarea în Runnable și raporteaz-o vizibil "
                    "(stare/mesaj) sau setează un UncaughtExceptionHandler.")
    return problems


def _cpp_runtime_safety_problems(code: str, rel: str) -> list[str]:
    """Plasă anti-crash pentru C++ (conservatoare, textuală): rezultate
    neverificate la system/popen, fopen fără verificare nullptr, fluxuri
    de fișier folosite fără verificarea stării. Limita cinstită: C++ nu
    se poate analiza complet textual — prindem doar tiparele clare."""
    name = rel or "Fișierul"
    stripped = _strip_comments_and_strings(code)
    problems: list[str] = []
    lines = stripped.split("\n")
    for idx, line in enumerate(lines, 1):
        # system/popen: rezultat aruncat sau atribuit dar neverificat
        m = re.search(r"\b(system|popen)\s*\(", line)
        if m:
            assign = re.search(r"(\w+)\s*=\s*(?:std::)?" + m.group(1) + r"\s*\(", line)
            if not assign:
                problems.append(
                    f"{name}: apelul {m.group(1)} de la linia {idx} își "
                    "aruncă rezultatul — eșecul procesului extern trece "
                    "neobservat. Verifică codul de întoarcere și "
                    "raportează eroarea vizibil.")
            else:
                var = assign.group(1)
                checked = any(
                    re.search(rf"\bif\s*\(\s*!?\s*{re.escape(var)}\b", ln)
                    or re.search(rf"\b{re.escape(var)}\s*(?:!=|==|<|>)", ln)
                    for ln in lines[idx:idx + 12])
                if not checked:
                    problems.append(
                        f"{name}: rezultatul {m.group(1)} de la linia "
                        f"{idx} e atribuit lui {var} dar nu e verificat "
                        "în următoarele linii — eșecul trece neobservat. "
                        "Verifică codul și raportează eroarea vizibil.")
        # fopen fără verificare nullptr
        m = re.search(r"(\w+)\s*=\s*(?:std::)?fopen\s*\(", line)
        if m:
            var = m.group(1)
            checked = any(
                re.search(rf"\bif\s*\(\s*!?\s*{re.escape(var)}\b", ln)
                or re.search(rf"\b{re.escape(var)}\s*(?:!=|==)\s*(?:nullptr|NULL)", ln)
                for ln in lines[idx:idx + 12])
            if not checked:
                problems.append(
                    f"{name}: fopen de la linia {idx} nu e verificat "
                    "împotriva nullptr — folosirea unui FILE* nul crapă "
                    "aplicația. Verifică deschiderea și raportează "
                    "eroarea vizibil.")
    # Fluxuri ifstream/ofstream folosite fără verificarea stării
    for m in re.finditer(r"\b(?:std::)?(ifstream|ofstream|fstream)\s+(\w+)", stripped):
        var = m.group(2)
        decl_line = stripped.count("\n", 0, m.start()) + 1
        used = bool(re.search(
            rf"\b{re.escape(var)}\s*(?:>>|<<|\.read\s*\(|\.write\s*\()", stripped))
        checked = bool(re.search(
            rf"\b{re.escape(var)}\s*\.\s*(?:is_open|good|fail)\s*\(", stripped)
            or re.search(rf"\bif\s*\(\s*!?\s*{re.escape(var)}\b", stripped))
        if used and not checked:
            problems.append(
                f"{name}: fluxul {var} (linia {decl_line}) e folosit "
                "fără verificarea stării (is_open()/good()/fail() sau "
                "if (!flux)) — un fișier nedeschis scrie/citește în gol "
                "și succesul e raportat pe presupunere. Verifică starea "
                "după deschidere și după scriere.")
    return problems


_JS_STATUS_TOKENS = (
    "textContent", "innerText", "innerHTML", "classList", "disabled",
    "style.display", "alert(", "setStatus", "showError", "showMessage",
    "loading", "spinner", "progress",
)


def _js_runtime_safety_problems(code: str, rel: str) -> list[str]:
    """Plasă anti-crash + feedback vizibil pentru JS/TS: fetch/XHR fără
    prindere, acțiuni fără stare vizibilă, căutare fără declanșator."""
    name = rel or "Fișierul"
    stripped = _strip_comments_and_strings(code)
    problems: list[str] = []
    tries = _brace_try_ranges(stripped)
    has_fetch = False
    for m in re.finditer(r"\bfetch\s*\(", stripped):
        has_fetch = True
        if any(s <= m.start() < e for s, e in tries):
            continue
        window = stripped[m.start():m.start() + 900]
        if ".catch(" in window:
            continue
        line_no = stripped.count("\n", 0, m.start()) + 1
        problems.append(
            f"{name}: fetch de la linia {line_no} nu are .catch și nu e "
            "în try/catch — o eroare de rețea devine promisiune respinsă "
            "neprinsă și utilizatorul nu vede nimic. Prinde eroarea și "
            "arată-o vizibil (mesaj de eroare în pagină).")
    if "XMLHttpRequest" in stripped and "onerror" not in stripped:
        problems.append(
            f"{name}: XMLHttpRequest fără onerror — eroarea de rețea "
            "trece neobservată. Adaugă onerror cu mesaj vizibil pentru "
            "utilizator.")
    if has_fetch or "XMLHttpRequest" in stripped:
        if not any(tok in code for tok in _JS_STATUS_TOKENS):
            problems.append(
                f"{name}: acțiunile asincrone (fetch/XHR) nu au nicio "
                "stare vizibilă în pagină (încărcare/rezultat/eroare) — "
                "pentru utilizator pagina pare moartă. Arată un indicator "
                "de încărcare cât durează cererea și rezultatul sau "
                "eroarea la final.")
    # Căutare doar la tastare, fără declanșator explicit
    input_handler = re.search(
        r"addEventListener\s*\(\s*['\"]input['\"]|oninput\s*=", code)
    if input_handler:
        window = stripped[input_handler.start():input_handler.start() + 900]
        does_search = bool(re.search(r"\bfetch\s*\(|search|caut", window, re.I))
        has_trigger = bool(re.search(
            r"addEventListener\s*\(\s*['\"](?:click|submit)['\"]|"
            r"onclick\s*=|onsubmit\s*=", code))
        if does_search and not has_trigger:
            problems.append(
                f"{name}: căutarea pornește doar la tastare (eveniment "
                "input), fără declanșator explicit vizibil. Adaugă un "
                "buton de căutare (lupă) lângă câmp sau submit pe "
                "formular — utilizatorul scrie, apasă butonul, căutarea "
                "pornește; tastarea rămâne doar supliment.")
    return problems


def _html_runtime_safety_problems(code: str, rel: str) -> list[str]:
    """Plasă pentru HTML: formular de căutare fără declanșator explicit."""
    name = rel or "Fișierul"
    problems: list[str] = []
    for m in re.finditer(r"<form\b[^>]*>(.*?)</form>", code or "", re.S | re.I):
        inner = m.group(1)
        has_input = bool(re.search(r"<input\b", inner, re.I))
        has_submit = bool(re.search(
            r"type\s*=\s*['\"]submit['\"]|<button\b", inner, re.I))
        if has_input and not has_submit:
            line_no = (code or "").count("\n", 0, m.start()) + 1
            problems.append(
                f"{name}: formularul de la linia {line_no} are câmp de "
                "introducere dar niciun buton de trimitere/căutare — "
                "utilizatorul nu are cum declanșa acțiunea vizibil. "
                "Adaugă un buton de căutare (lupă/submit) lângă câmp.")
    return problems


def runtime_safety_problems(code: str, rel: str = "") -> list[str]:
    """Plasa anti-crash + feedback vizibil, pe limbajul fișierului.

    Aceleași trei principii pe toate limbajele fabricii (PR #29 Kotlin/
    Android, PR #31 generalizare): operațiile eșuate nu închid
    aplicația, utilizatorul vede încărcarea/rezultatul/eroarea, căutarea
    are declanșator explicit. Tiparele locale sunt conservatoare."""
    if not code:
        return []
    suffix = Path(rel).suffix.lower()
    if suffix == ".kt":
        return _kt_runtime_safety_problems(code, rel)
    if suffix == ".py":
        return _py_runtime_safety_problems(code, rel)
    if suffix == ".java":
        return _java_runtime_safety_problems(code, rel)
    if suffix in (".cpp", ".cc", ".cxx", ".h", ".hpp"):
        return _cpp_runtime_safety_problems(code, rel)
    if suffix in (".js", ".ts"):
        return _js_runtime_safety_problems(code, rel)
    if suffix in (".html", ".htm"):
        return _html_runtime_safety_problems(code, rel)
    return []


#: Id-uri de secțiuni reciproc exclusive (comutate din cod, ex. tab-uri).
_SECTION_ID_HINTS = ("section", "page", "tab", "panel", "screen", "content")


# --------------------------------------------------------------------------- #
# Fișe de fapte API per bibliotecă externă (PR #35)
#
# Cazul real (WizMusic, 2026-12-21, commit 3074025): YtdlManager a primit
# OK 1000 la review, dar apela YoutubeDL.execute cu parametrii inventați
# `stringCallback`/`progressCallback` — build-ul a picat la compileDebugKotlin.
# Plasa între fișiere verifică apelurile interne ale proiectului, nu
# bibliotecile externe, iar faptele API din promptul inițial nu ajungeau în
# sarcinile de audit/reparație. De aici: fișe de fapte verificate per
# bibliotecă cunoscută, injectate în orice sarcină a fișierelor care o
# importă (generare, reparație, audit, escaladare, corecție Gradle), plus o
# verificare deterministă a apelurilor cunoscute (parametri inventați).
# Registrul e extensibil: o bibliotecă nouă = o intrare nouă, fără rețea.
# --------------------------------------------------------------------------- #

EXTERNAL_API_FACTS: list[dict] = [
    {
        "name": "youtubedl-android 0.18.1",
        "markers": ("com.yausername.youtubedl_android", "YoutubeDL",
                    "youtubedl-android"),
        "facts": (
            "External library facts — youtubedl-android 0.18.1 "
            "(io.github.junkfood02.youtubedl-android:library:0.18.1, "
            "Maven Central). Use ONLY this real API:\n"
            "- Imports: com.yausername.youtubedl_android.YoutubeDL, "
            "com.yausername.youtubedl_android.YoutubeDLRequest, "
            "com.yausername.youtubedl_android.YoutubeDLException, "
            "com.yausername.youtubedl_android.DownloadProgressCallback.\n"
            "- YoutubeDL.getInstance().init(context) — call once at start "
            "(on Dispatchers.IO, inside try/catch or runCatching).\n"
            "- YoutubeDL.getInstance().updateYoutubeDL(context, "
            "YoutubeDL.UpdateChannel._STABLE) — returns UpdateStatus; "
            "call it on first start, before searches/downloads.\n"
            "- Build a request: val request = YoutubeDLRequest(url); "
            "request.addOption(\"--dump-json\"); "
            "request.addOption(\"-f\", \"bestaudio[ext=m4a]/bestaudio\").\n"
            "- Execute: val response = YoutubeDL.getInstance().execute("
            "request, processId, callback) where processId: String? "
            "(null is fine) and callback: DownloadProgressCallback? "
            "(null is fine). It returns YoutubeDLResponse; the command "
            "output is response.out (a String). There is NO line-callback "
            "parameter: parse response.out yourself (split lines, "
            "JSONObject per line for --dump-json).\n"
            "- Progress: object : DownloadProgressCallback { override "
            "fun onProgressUpdate(progress: Float, etaInSeconds: Long, "
            "line: String) { ... } } — progress is already percent "
            "0-100. There are NO parameters named stringCallback or "
            "progressCallback anywhere in this library.\n"
            "- Search: YoutubeDLRequest(\"ytsearch10:$query\") with "
            "addOption(\"--flat-playlist\") and addOption(\"--dump-json\"); "
            "parse response.out lines as JSON (id, title, uploader, "
            "duration, thumbnail). There is NO getInfo() method.\n"
            "- Stream URL: addOption(\"-f\", \"bestaudio[ext=m4a]/bestaudio\") "
            "and addOption(\"--get-url\"); the URL is response.out.trim().\n"
            "- Download: addOption(\"-f\", \"bestaudio[ext=m4a]/bestaudio\") "
            "and addOption(\"-o\", outputTemplate); afterwards verify the "
            "real file exists on disk before reporting success.\n"
            "- execute() throws YoutubeDLException and InterruptedException "
            "— catch both (or Throwable via runCatching) and return an "
            "error state; never let them escape toward the UI.\n"
            "- AndroidManifest needs android:extractNativeLibs=\"true\"."
        ),
        "forbidden": [
            (r"\bstringCallback\s*=",
             "parametrul `stringCallback` nu există în youtubedl-android "
             "0.18.1 — execute(request, processId, callback) întoarce un "
             "YoutubeDLResponse, iar ieșirea se citește din response.out "
             "și se parsează linie cu linie"),
            (r"\bprogressCallback\s*=",
             "parametrul `progressCallback` nu există în youtubedl-android "
             "0.18.1 — progresul vine prin DownloadProgressCallback "
             "(onProgressUpdate(progress: Float, etaInSeconds: Long, "
             "line: String)), al treilea argument al lui execute()"),
            (r"\.getInfo\s*\(",
             "metoda `getInfo()` nu există în youtubedl-android 0.18.1 — "
             "căutarea se face cu YoutubeDLRequest(\"ytsearch10:$query\") "
             "+ --flat-playlist + --dump-json, parsând response.out"),
        ],
    },
]


def external_api_facts_for(rel: str, *texts: str) -> str:
    """Fișele de fapte API pentru bibliotecile atinse de sarcină.

    O bibliotecă e „atinsă" când un marker al ei apare în oricare dintre
    textele sarcinii (codul curent, cerințe, descriere, contract, erori).
    Fișa se injectează întreagă: modelul scrie împotriva API-ului real,
    nu împotriva unuia ghicit."""
    haystack = "\n".join(t for t in texts if t)
    if not haystack:
        return ""
    blocks: list[str] = []
    for entry in EXTERNAL_API_FACTS:
        if any(marker in haystack for marker in entry["markers"]):
            blocks.append(entry["facts"])
    return "\n\n".join(blocks)


def external_api_problems(code: str, rel: str = "") -> list[str]:
    """Apeluri inventate către biblioteci externe cunoscute (PR #35).

    Determinist, fără model: parametrii/metodele interzise din fișa de
    fapte sunt respinși local cu forma corectă numită, înainte de review —
    review-ul Gemini a dat OK 1000 pe `stringCallback` inventat pentru că
    nu verifică API-urile externe. Se aplică doar fișierelor care importă
    biblioteca (marker prezent în cod)."""
    if not code:
        return []
    problems: list[str] = []
    for entry in EXTERNAL_API_FACTS:
        if not any(marker in code for marker in entry["markers"]):
            continue
        for pattern, reason in entry["forbidden"]:
            m = re.search(pattern, code)
            if m:
                line_no = code.count("\n", 0, m.start()) + 1
                problems.append(
                    f"API extern inventat ({entry['name']}) la linia "
                    f"{line_no}: {reason}. "
                    f"/ Invented external API ({entry['name']}) at line "
                    f"{line_no} — use only the real API from the library "
                    "fact sheet in this prompt.")
    return problems


def layout_overlap_problems(code: str, rel: str = "") -> list[str]:
    """Secțiuni suprapuse fără gone inițial într-un FrameLayout (cazul WizMusic).

    Cazul real (2026-12-20, captură de pe telefon): search_section și
    library_section stăteau în același FrameLayout fără
    android:visibility="gone" pe vreuna — la pornire amândouă erau
    vizibile și câmpul de filtrare al bibliotecii se desena peste câmpul
    de căutare („textul se vede peste"). Codul comuta vizibilitatea doar
    la selectarea unui tab, deci suprapunerea persista până atunci.

    Plasă conservatoare: într-un FrameLayout, copiii direcți-containere
    cu id-uri de secțiune (section/page/tab/panel/screen/content), cel
    puțin doi, trebuie să pornească cu exact unul vizibil — ceilalți cu
    visibility="gone" în XML. Suprapunerile legitime (un singur copil,
    overlay cu gone pe container) nu se semnalează."""
    if not code or not rel.endswith(".xml"):
        return []
    name = rel or "Layout-ul"
    try:
        root = ET.fromstring(code)
    except ET.ParseError:
        return []  # XML malformat e treaba altei plase
    ns = "{http://schemas.android.com/apk/res/android}"
    problems: list[str] = []
    for frame in root.iter():
        if not frame.tag.rsplit("}", 1)[-1].endswith("FrameLayout"):
            continue
        sections: list[tuple[str, bool]] = []
        for child in frame:
            cid = child.get(ns + "id", "")
            cid = cid.rsplit("/", 1)[-1]
            if not cid or not any(h in cid.lower() for h in _SECTION_ID_HINTS):
                continue
            gone = child.get(ns + "visibility", "") == "gone"
            sections.append((cid, gone))
        if len(sections) < 2:
            continue
        visible = [cid for cid, gone in sections if not gone]
        if len(visible) > 1:
            problems.append(
                f"{name}: secțiunile {', '.join(visible)} stau în același "
                "FrameLayout și pornesc toate vizibile — se suprapun la "
                "lansare (text peste text). Lasă exact una vizibilă în "
                "XML, pune android:visibility=\"gone\" pe celelalte și "
                "setează vizibilitatea inițială din cod la pornire.")
    return problems


def diff_marker_problem(code: str, rel: str = "") -> Optional[str]:
    """Marcaj de diff/conflict rămas în cod: fișierul e corupt, nu „terminat".

    Cazul real (WizMusic, 2026-12-20): LibraryManager.kt conținea marcaje
    de diff în loc de cod Kotlin valid, dar trecuse ca „deja terminat" la
    reluare; auditul l-a găsit abia la verificarea finală. Marcajele prinse:
    <<<<<<<, >>>>>>>, ||||||| (inclusiv formele SEARCH/REPLACE ale fabricii),
    separatorul ======= pe linie proprie, antetul de hunk @@ și linia
    „diff --git" — toate pe linie proprie, cu linia numită în motiv.
    Un ======= într-un comentariu sau șir e legitim și trece: liniile din
    comentarii-bloc, comentarii XML și șiruri pe mai multe linii sunt sărite.
    Fișierele .md sunt exceptate (documentația poate cita diff-uri)."""
    if not code or rel.lower().endswith(".md"):
        return None
    name = rel or "Fișierul"
    block_end: Optional[str] = None  # închiderea blocului curent (comentariu/șir)
    for line_no, line in enumerate(code.replace("\r\n", "\n").split("\n"), 1):
        stripped = line.strip()
        if block_end is not None:
            if block_end in line:
                block_end = None
            continue
        if not stripped:
            continue
        marker: Optional[str] = None
        if stripped.startswith(("<<<<<<<", ">>>>>>>", "|||||||")):
            marker = stripped[:7]
        elif len(stripped) >= 7 and stripped.strip("=") == "":
            marker = "======="
        elif stripped == "@@" or re.match(r"^@@[ \t]", stripped):
            marker = "@@"
        elif stripped.startswith("diff --git "):
            marker = "diff --git"
        elif re.match(r"^(SEARCH|REPLACE)[ \t]*:[ \t]*$", stripped) or \
                re.match(r"^BODY[ \t]*:[ \t]*[A-Za-z_]\w*[ \t]*$", stripped):
            # Dialectul cu două puncte rămas în candidat (cazul storage.py,
            # 2026-12-25): marcajul se parsează/îmbină înainte, niciodată
            # nu se salvează în fișier ca „cod".
            marker = stripped.split(":")[0] + ":"
        if marker is not None:
            return (f"{name} conține un marcaj de diff/conflict la linia "
                    f"{line_no}: {marker!r}. Fișierul e corupt (patch sau "
                    "conflict nesalvat corect), nu cod valid: rescrie "
                    "fișierul complet, fără blocuri SEARCH/REPLACE și "
                    "fără marcaje de conflict.")
        # Deschideri de bloc pe mai multe linii (comentariu/șir): conținutul
        # lor nu e cod, deci un ======= legitim acolo nu e marcaj.
        if not stripped.startswith(("//", "#")):
            for opener, closer in (("/*", "*/"), ("<!--", "-->"),
                                   ('"""', '"""'), ("'''", "'''")):
                idx = line.find(opener)
                if idx != -1 and line.find(closer, idx + len(opener)) == -1:
                    block_end = closer
                    break
    return None


def sanity_problem(code: str, rel: str = "", allow_placeholders: bool = False) -> Optional[str]:
    """Verifică rapid dacă codul generat are erori evidente de structură.

    allow_placeholders=True doar pentru scheletul incremental (Apelul 0):
    placeholder-ele TODO() și corpurile goale sunt starea așteptată acolo,
    pentru că incrementurile le înlocuiesc unul câte unul — dar asamblarea
    finală e judecată cu verificarea normală, fără scutire."""
    if not code or not code.strip():
        return "Codul generat este gol."
    marker_prob = diff_marker_problem(code, rel)
    if marker_prob:
        return marker_prob
    if not rel.endswith(".md"):
        for line in code.splitlines():
            if _is_lone_marker_line(line):
                return (f"Răspunsul conține un marcaj de patch rătăcit pe o linie separată: "
                        f"{line.strip()[:40]!r}.")
    if "```" in code and not rel.endswith(".md"):
        return "Răspunsul conține fence-uri markdown (```)."
    if re.match(r"\s*(NEED_FILE|ASK_GEMINI|NEED_FUNC):", code):
        return "Răspunsul este o cerere, nu cod."
    # PR #54: «No changes are required.» e un răspuns fără schimbări, nu
    # cod — respins numit (ca ALREADY_IMPLEMENTED fără dovezi), nu
    # SyntaxError linia 1 la îmbinare.
    if re.match(r"\s*(?:\*\*)?no changes?(?: are)? (?:required|needed|necessary)\b",
                code, re.I) or re.match(
                r"\s*(?:\*\*)?nothing (?:to change|needs? changing)\b", code, re.I):
        return ("Răspunsul spune că nu sunt necesare schimbări, fără dovezi "
                "ALREADY_IMPLEMENTED — nu e cod și nu se salvează.")
    # PR #52: cererea scrisa in interiorul codului nu ajunge in fisier.
    for line in code.splitlines():
        if re.match(r"\s*NEED_(FILE|FUNC|FACT):", line):
            return ("Codul contine o cerere NEED_ in interior — cererea "
                    "se serveste, nu se salveaza ca cod.")
    if rel.endswith((".kt", ".java", ".kts", ".gradle")) and code.count("{") != code.count("}"):
        return "Acolade neechilibrate: fișierul pare tăiat."
    if rel.endswith((".kts", ".gradle")):
        gradle_prob = _gradle_sanity_problem(code, rel)
        if gradle_prob:
            return gradle_prob
    download_prob = dishonest_download_problem(code, rel)
    if download_prob:
        return download_prob
    # PR #35: apelurile inventate către biblioteci externe cunoscute se
    # resping local, cu forma corectă numită — review-ul nu verifică
    # API-urile externe (cazul stringCallback, OK 1000 pe cod necompilabil).
    api_probs = external_api_problems(code, rel)
    if api_probs:
        return api_probs[0]
    todo_prob = None if allow_placeholders else _todo_call_problem(code, rel)
    if todo_prob:
        return todo_prob
    if not allow_placeholders:
        skeleton_prob = skeleton_like_problem(code, rel)
        if skeleton_prob:
            return skeleton_prob
    safety_probs = runtime_safety_problems(code, rel)
    if safety_probs:
        return safety_probs[0]
    overlap_probs = layout_overlap_problems(code, rel)
    if overlap_probs:
        return overlap_probs[0]
    return None


_MAIN_DECL_PATTERNS = (
    # Kotlin / Java: clase, obiecte, interfețe
    re.compile(
        r"^\s*(?:(?:public|private|internal|protected|data|sealed|open|abstract|final)\s+)*"
        r"(?:class|interface|object|enum\s+class)\s+(\w+)", re.M),
    # Python: clase la nivel superior
    re.compile(r"^class\s+(\w+)", re.M),
    # C++: clase/structuri
    re.compile(r"^\s*(?:class|struct)\s+(\w+)", re.M),
    # JS/TS: clase
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?class\s+(\w+)", re.M),
)
_FUNC_DECL_PATTERNS = (
    re.compile(r"^(?:async\s+)?def\s+(\w+)", re.M),
    re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+(\w+)", re.M),
    re.compile(r"^\s*(?:(?:public|private|internal|protected|suspend|override)\s+)*fun\s+(\w+)", re.M),
)


def _main_declaration_names(code: str) -> list[str]:
    """Numele declarațiilor principale (clase, altfel funcții de nivel superior)."""
    names: list[str] = []
    for pattern in _MAIN_DECL_PATTERNS:
        for name in pattern.findall(code or ""):
            if name not in names:
                names.append(name)
    if names:
        return names
    for pattern in _FUNC_DECL_PATTERNS:
        for name in pattern.findall(code or ""):
            if name not in names:
                names.append(name)
    return names


def collapsed_candidate_problem(code: str, rel: str, best_code: str) -> Optional[str]:
    """Plasă împotriva candidaților prăbușiți (cazul real: 6 linii peste 325).

    Un candidat care micșorează drastic fișierul față de cea mai bună
    versiune existentă (sub un sfert din linii, pe un fișier substanțial)
    ȘI pierde toate declarațiile principale ale ei nu e o rescriere — e o
    prăbușire. Îl respingem local, cu motivul numit, iar versiunea bună
    rămâne pe disc. O rescriere legitimă mai scurtă, dar completă
    (declarațiile principale prezente), trece."""
    if not code or not best_code:
        return None
    best_lines = [ln for ln in best_code.splitlines() if ln.strip()]
    if len(best_lines) < 40:
        return None  # fișier mic: micșorarea nu e dovadă de prăbușire
    cand_lines = [ln for ln in code.splitlines() if ln.strip()]
    if len(cand_lines) * 4 >= len(best_lines):
        return None  # nu e o micșorare drastică
    best_decls = _main_declaration_names(best_code)
    if not best_decls:
        return None
    cand_decls = set(_main_declaration_names(code))
    if cand_decls & set(best_decls):
        return None  # declarația principală e prezentă: rescriere legitimă
    missing = ", ".join(f"«{n}»" for n in best_decls[:3])
    return (
        f"Candidatul are doar {len(cand_lines)} linii față de {len(best_lines)} ale celei "
        f"mai bune versiuni și pierde declarația principală {missing} — pare o prăbușire, "
        "nu o rescriere. Respins local; versiunea bună rămâne pe disc."
    )

_FUNC_DECL_RES = (
    # Kotlin: fun nume(...) (cu modificatori opționali)
    re.compile(
        r"^\s*(?:(?:public|private|protected|internal|override|suspend|inline|"
        r"final|open|abstract|operator|infix|tailrec)\s+)*fun\s+"
        r"(?:<[^>]+>\s*)?(?:[\w<>?,.\[\] ]+\.)?(\w+)\s*\("),
    # Java: public Tip nume(...)
    re.compile(
        r"^\s*(?:@\w+(?:\([^)]*\))?\s*)*(?:public|private|protected)\s+"
        r"(?:static\s+|final\s+|synchronized\s+|abstract\s+)*"
        r"[\w<>\[\],.?]+\s+(\w+)\s*\("),
    # JS/TS: function nume(...) / export function
    re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+(\w+)\s*\("),
    # C++: Tip nume(...) { / Tip Clasa::nume(...) {
    re.compile(
        r"^\s*(?:[\w:<>\*&]+\s+)+(?:\w+::)?(\w+)\s*\([^;]*\)\s*"
        r"(?:const\s*)?(?:noexcept\s*)?\{"),
)


def _function_bodies(code: str, rel: str) -> list[tuple[str, str, int]]:
    """Corpurile funcțiilor dintr-un fișier: [(nume, text_corp, linie_start)].

    Limbajele cu acolade: corpul ține de la declarație până când adâncimea
    acoladelor revine la nivelul declarației. Python: indentare. Folosit de
    plasele locale care judecă o funcție întreagă (descărcare cinstită),
    nu linii izolate."""
    lines = (code or "").replace("\r\n", "\n").split("\n")
    suffix = Path(rel).suffix.lower()
    bodies: list[tuple[str, str, int]] = []
    if suffix == ".py":
        idx = 0
        while idx < len(lines):
            m = re.match(r"^(\s*)(?:async\s+)?def\s+(\w+)\s*\(", lines[idx])
            if not m:
                idx += 1
                continue
            base_indent = len(m.group(1))
            end = len(lines)
            for j in range(idx + 1, len(lines)):
                if lines[j].strip() and (len(lines[j]) - len(lines[j].lstrip(" "))) <= base_indent:
                    end = j
                    break
            bodies.append((m.group(2), "\n".join(lines[idx:end]), idx + 1))
            idx = end
        return bodies
    if suffix not in (".kt", ".java", ".js", ".ts", ".kts",
                      ".cpp", ".cc", ".cxx", ".h", ".hpp"):
        return bodies
    depth = 0
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        name: Optional[str] = None
        # Linia de declarație a unei clase cu apel de constructor
        # (`class MainActivity : AppCompatActivity() {`) nu e o funcție:
        # tiparul C++ ar înghiți tot corpul clasei ca pe un corp de funcție.
        if re.search(r"\b(?:class|interface|object|struct|enum)\s+\w+", line):
            depth += line.count("{") - line.count("}")
            idx += 1
            continue
        for pattern in _FUNC_DECL_RES:
            m = pattern.match(line)
            if m:
                name = m.group(1)
                break
        if name is None:
            depth += line.count("{") - line.count("}")
            idx += 1
            continue
        base_depth = depth
        start = idx
        # Semnătura poate ține mai multe linii (parametri pe rânduri separate):
        # o scanăm până la echilibrarea parantezelor, nu o tăiem după 3 linii
        # (cazul real downloadSong: semnătură pe 5 linii, corpul după).
        paren = 0
        sig_end = idx
        while sig_end < len(lines) and sig_end - start < 12:
            paren += lines[sig_end].count("(") - lines[sig_end].count(")")
            sig_end += 1
            if paren <= 0:
                break
        sig_text = "\n".join(lines[start:sig_end])
        if "{" not in sig_text:
            # Fără acoladă în semnătură: corp-expresie scurt sau declarație
            # abstractă — corpul e semnătura însăși.
            bodies.append((name, sig_text, start + 1))
            idx = sig_end
            continue
        opened = False
        while idx < len(lines):
            depth += lines[idx].count("{") - lines[idx].count("}")
            if "{" in lines[idx]:
                opened = True
            idx += 1
            if opened and depth <= base_depth:
                break
            if not opened and idx - start > 12:
                break
        bodies.append((name, "\n".join(lines[start:idx]), start + 1))
    return bodies


def _body_inner_is_empty(name: str, body: str, rel: str) -> bool:
    """Corpul unei funcții e gol/stub? (fără instrucțiuni după curățarea comentariilor)

    Gol înseamnă: acolade goale, doar comentarii, `pass`/`...` singur sau
    nimic între semnătură și sfârșitul corpului. Declarațiile abstracte
    (fără corp) și corpurile-expresie (`fun f() = 42`) NU sunt goale.
    Constructorii impliciți (numele = numele clasei) sunt scutiți."""
    suffix = Path(rel).suffix.lower()
    stripped = _strip_comments_and_strings(body or "")
    if suffix == ".py":
        lines = stripped.splitlines()
        # Sare semnătura (poate ține mai multe linii, până la linia cu „:" final).
        start = 0
        for i, line in enumerate(lines):
            if line.rstrip().endswith(":"):
                start = i + 1
                break
        inner = "\n".join(lines[start:])
        tokens = [t for t in re.split(r"\s+", inner.strip()) if t]
        return not tokens or all(t in ("pass", "...") for t in tokens)
    if "{" not in stripped:
        # Fără acoladă: corp-expresie (are conținut) sau declarație abstractă.
        return False
    open_idx = stripped.find("{")
    close_idx = stripped.rfind("}")
    inner = stripped[open_idx + 1:close_idx] if close_idx > open_idx else stripped[open_idx + 1:]
    # Corpuri imbricate goale rămân goale după scoaterea acoladelor/punctuației.
    tokens = [t for t in re.split(r"[\s;{}]+", inner.strip()) if t]
    return not tokens


def empty_function_bodies(code: str, rel: str = "") -> list[tuple[str, int]]:
    """Funcțiile/metodele cu corp gol sau stub: [(nume, linie_start)].

    Cazul real (WizMusic MainActivity, 2026-12-21): asamblarea incrementală
    a produs un schelet de 38 de linii cu metode goale, care a trecut
    validarea de exporturi pentru că verificarea căuta doar marcaje TODO.
    Corpul gol se judecă pe corpul întreg al funcției, după curățarea
    comentariilor și șirurilor — un corp cu doar un comentariu e tot gol."""
    bodies = _function_bodies(code or "", rel)
    if not bodies:
        return []
    class_names = {
        m.group(1)
        for m in re.finditer(r"\b(?:class|struct)\s+(\w+)", _strip_comments_and_strings(code or ""))
    }
    empty: list[tuple[str, int]] = []
    for name, body, line_no in bodies:
        if name in class_names:
            continue  # constructor implicit: corpul gol poate fi legitim
        if _body_inner_is_empty(name, body, rel):
            empty.append((name, line_no))
    return empty


def skeleton_like_problem(code: str, rel: str = "") -> Optional[str]:
    """Candidatul e doar un schelet (toate funcțiile au corpuri goale)?

    Respinge local scheletul care ar fi salvat ca fișier terminat: cel
    puțin 2 funcții și fiecare cu corp gol. Un fișier real cu o metodă
    goală printre altele implementate trece — îl judecă review-ul și
    validarea incrementală pe simbolurile din contract."""
    bodies = _function_bodies(code or "", rel)
    if len(bodies) < 2:
        return None
    empty = empty_function_bodies(code, rel)
    if len(empty) < len(bodies):
        return None
    names = ", ".join(f"«{n}»" for n, _ in empty[:4])
    return (
        f"Candidatul e doar un schelet: toate cele {len(bodies)} funcții au "
        f"corpuri goale ({names}). Implementează corpurile reale; un schelet "
        "nu e un fișier terminat."
    )


_MEDIA_EXTS = {
    "m4a", "mp3", "mp4", "webm", "ogg", "wav", "flac", "opus", "aac",
    "mkv", "mov", "avi", "mpg", "mpeg",
}
_EXISTS_RES = (
    re.compile(r"\.exists\s*\("),
    re.compile(r"\.isFile\b"),
    re.compile(r"Files\.exists"),
    re.compile(r"os\.path\.(?:exists|isfile|getsize)"),
    re.compile(r"filesystem::exists"),
    re.compile(r"\.is_open\s*\("),
)
_DOWNLOAD_OP_RES = (
    re.compile(r"\bexecute\s*\("),
    re.compile(r"\bopenConnection\b"),
    re.compile(r"\bHttpURLConnection\b"),
    re.compile(r"\bYoutubeDLRequest\b"),
    re.compile(r"\baddOption\s*\("),
    re.compile(r"\brequests\.(?:get|post|request)\s*\("),
    re.compile(r"\burlretrieve\b"),
    re.compile(r"\bdownload\w*\s*\(", re.I),
    re.compile(r"\bsystem\s*\("),
    re.compile(r"\bpopen\s*\("),
    re.compile(r"\bfetch\s*\("),
)
_SELF_WRITE_RES = (
    re.compile(r"\.writeBytes\s*\("),
    re.compile(r"\.writeText\s*\("),
    re.compile(r"\.write_bytes\s*\("),
    re.compile(r"\.write_text\s*\("),
    re.compile(r"\.outputStream\s*\("),
    re.compile(r"\.copyTo\s*\("),
    re.compile(r"\.transferTo\s*\("),
    re.compile(r"open\([^)]*['\"][wa]b?['\"]"),
)
_FORMAT_OPTION_RES = (
    re.compile(r"""["']-f["']"""),
    re.compile(r"""["']--format["']"""),
    re.compile(r"""["']-x["']"""),
    re.compile(r"""["']--extract-audio["']"""),
    re.compile(r"""["']--audio-format["']"""),
    re.compile(r"""["']format["']\s*:"""),
    re.compile(r"\bformat\s*="),
)
_OUTPUT_TEMPLATE_RES = (
    re.compile(r"""["']-o["']"""),
    re.compile(r"""["']--output["']"""),
    re.compile(r"%\(ext\)s"),
    re.compile(r"\bouttmpl\b"),
)


def _assumed_file_ext(body: str, rel: str) -> Optional[str]:
    """Extensia literală presupusă de o construcție File/Path din corp, sau None."""
    if Path(rel).suffix.lower() == ".py":
        patterns = (
            r"Path\s*\([^)]*?[\"'][^\"']*\.(\w{2,5})[\"']",
            r"/\s*f?[\"'][^\"']*\.(\w{2,5})[\"']",
            r"os\.path\.join\s*\([^)]*?[\"'][^\"']*\.(\w{2,5})[\"']",
        )
    else:
        patterns = (
            r"File\s*\([^)]*?[\"'][^\"']*\.(\w{2,5})[\"']",
            r"fopen\s*\([^)]*?[\"'][^\"']*\.(\w{2,5})[\"']",
            r"(?:ofstream|ifstream|fstream)\s+\w+\s*\(\s*[\"'][^\"']*\.(\w{2,5})[\"']",
        )
    for pattern in patterns:
        m = re.search(pattern, body)
        if m:
            return m.group(1).lower()
    return None


def dishonest_download_problem(code: str, rel: str = "") -> Optional[str]:
    """Descărcare necinstită: succes raportat pe un fișier presupus, neverificat.

    Cazul real (WizMusic, 2026-12-20): `downloadSong` nu cerea formatul
    audio (lipsea `-f`), verifica doar că ieșirea procesului e ne-goală și
    întorcea `File(outputDir, "${song.id}.m4a")` fără verificare pe disc —
    fișierul real putea fi alt format (sau lipsea), biblioteca arăta
    iconița de fișier lipsă și redarea offline cădea pe streaming.

    Plasa, conservatoare: într-o funcție care descarcă printr-un proces/
    cerere externă și presupune un fișier cu extensie literală, cere (a)
    verificarea existenței fișierului rezultat pe disc înainte de succes și
    (b) formatul cerut explicit când ieșirea e un șablon (`-o`/`%(ext)s`)
    iar extensia presupusă e media. Fișierele scrise de funcția însăși
    (writeBytes etc.) nu se semnalează: scrierea reușită e dovada."""
    suffix = Path(rel).suffix.lower()
    if suffix not in (".kt", ".java", ".py", ".js", ".ts",
                      ".cpp", ".cc", ".cxx", ".h", ".hpp"):
        return None
    for name, body, start_line in _function_bodies(code, rel):
        ext = _assumed_file_ext(body, rel)
        if not ext:
            continue
        # Corpul fără linia declarației: numele funcției (downloadSong)
        # nu e o operație de descărcare.
        body_rest = "\n".join(body.split("\n")[1:])
        if not any(p.search(body_rest) for p in _DOWNLOAD_OP_RES):
            continue
        if any(p.search(body_rest) for p in _SELF_WRITE_RES):
            continue
        has_exists = any(p.search(body) for p in _EXISTS_RES)
        has_format = any(p.search(body) for p in _FORMAT_OPTION_RES)
        has_template = any(p.search(body) for p in _OUTPUT_TEMPLATE_RES)
        problems: list[str] = []
        if not has_exists:
            problems.append(
                f"presupune fișierul cu extensia .{ext} fără să verifice "
                "existența lui pe disc (succesul trebuie raportat pe "
                "fișierul real găsit, cu extensia lui reală, nu pe "
                "presupunere sau pe ieșire ne-goală a procesului)")
        if ext in _MEDIA_EXTS and has_template and not has_format:
            problems.append(
                f"nu cere formatul explicit (lipsește -f/--format), deși "
                f"presupune extensia .{ext}: cere formatul (ex. "
                "-f bestaudio[ext=m4a]/bestaudio) sau găsește fișierul "
                "real produs de descărcare")
        if problems:
            return (f"{rel}: funcția {name} (linia {start_line}) "
                    + "; ".join(problems) + ".")
    return None


def _gradle_sanity_problem(code: str, rel: str) -> Optional[str]:
    """Plasă locală pentru fișierele Gradle: prinde candidații goi/trunchiați fără să aștepte Gemini."""
    name = Path(rel).name.lower()
    code_lines = [ln for ln in code.splitlines() if ln.strip() and not ln.strip().startswith("//")]
    if len(code_lines) < 3:
        return (f"{rel} are doar {len(code_lines)} linii de cod; un fișier Gradle valid conține "
                "blocuri (plugins/android/dependencies), nu o singură linie.")
    if name in ("build.gradle.kts", "build.gradle"):
        is_app_module = rel.startswith("app/") or "/app/" in rel
        if is_app_module:
            if not re.search(r"\bandroid\s*\{", code):
                return f"{rel} nu conține blocul android {{ ... }} (obligatoriu în modulul app)."
        elif not re.search(r"\b(?:plugins|buildscript|android)\s*\{", code):
            return f"{rel} nu conține niciun bloc plugins/buildscript/android."
        # Plugin aplicat de două ori (id + alias din catalog) = build picat la
        # configurare („Cannot add extension with name 'kotlin'"), înainte de
        # compilarea codului. Îl prindem local, fără o rundă Gradle + Gemini.
        applied = "\n".join(ln for ln in code_lines if "apply false" not in ln)
        kotlin_apps = len(re.findall(
            r"""org\.jetbrains\.kotlin\.android|kotlin\(\s*["']android["']\s*\)"""
            r"""|libs\.plugins\.kotlin[.\-]android|libs\.plugins\.android[.\-]kotlin"""
            r"""|apply\s+plugin:\s*["']kotlin-android["']""", applied))
        if kotlin_apps > 1:
            return (f"{rel} aplică pluginul Kotlin Android de {kotlin_apps} ori "
                    "(id și/sau alias din catalog) — Gradle pică la configurare cu "
                    "„Cannot add extension with name 'kotlin'\". Păstrează o singură "
                    "aplicare (de preferat aliasul libs.plugins.kotlin.android) și "
                    "șterge celelalte linii de aplicare.")
        android_apps = len(re.findall(
            r"""com\.android\.application|libs\.plugins\.android[.\-]application"""
            r"""|apply\s+plugin:\s*["']com\.android\.application["']""", applied))
        if android_apps > 1:
            return (f"{rel} aplică pluginul Android Application de {android_apps} ori "
                    "(id și/sau alias din catalog) — Gradle pică la configurare. "
                    "Păstrează o singură aplicare (de preferat aliasul "
                    "libs.plugins.android.application) și șterge celelalte linii.")
    elif name in ("settings.gradle.kts", "settings.gradle"):
        if not re.search(r"\binclude\s*\(", code) and "rootProject" not in code:
            return f"{rel} nu conține include(...) sau rootProject (obligatoriu în settings)."
    return None

_HARMONY_MARKER_RE = re.compile(
    r"<\|[^|>]{1,40}\|>(?:analysis|commentary|final)?", re.I)


def strip_harmony_markers(text: str) -> str:
    """Curăță marcajele de canal Harmony scurse în text (PR #52).

    Cazul real (2026-12-26, main.py): gândirea lui gpt-oss a curs cu
    `<|channel|>analysis<|message|>` lipite de cereri NEED_FILE repetate
    de sute de ori. Marcajele nu ajung niciodată în fișier sau în
    cereri; cererea lipită de marcaj se deslipește pe linie proprie.
    """
    cleaned = _HARMONY_MARKER_RE.sub("\n", text or "")
    # «player.pyNEED_FILE» lipit: cererea e pentru player.py.
    cleaned = re.sub(r"([\w./-]+\.[A-Za-z]{1,5})NEED_FILE\b",
                     r"NEED_FILE: \1", cleaned)
    cleaned = re.sub(r"(?<=[^\s])(NEED_(?:FILE|FUNC|FACT):)", r"\n\1", cleaned)
    return cleaned


def extract_embedded_requests(text: str) -> tuple[str, list[str]]:
    """Scoate cererile NEED_* din interiorul răspunsului (PR #52).

    Cazul real (2026-12-26): NEED_FILE scris în cod ajungea la sanity
    ca SyntaxError și incrementul era respins/restaurat. Cererile se
    extrag și se servesc înainte de îmbinare, niciodată salvate ca cod.
    Întoarce (text fără liniile de cerere, cereri deduplicate canonic).
    """
    cleaned = strip_harmony_markers(text or "")
    kept: list[str] = []
    requests: list[str] = []
    seen: set[str] = set()
    for line in cleaned.splitlines():
        match = re.match(r"\s*NEED_(?:FILE|FUNC|FACT):\s*([^\n\r`]+)", line)
        if match:
            value = match.group(1).strip().strip(" ?`'\"")
            value = re.sub(r"\s+\d+-\d+$", "", value)
            if value.lower().endswith(":full_file"):
                value = value[:-len(":full_file")]
            key = canonical_request_key(value)
            if value and key not in seen:
                seen.add(key)
                requests.append(value)
            continue
        kept.append(line)
    return "\n".join(kept), requests


def detect_repetition(text: str) -> bool:
    """Buclă repetitivă în răspuns/gândire (PR #52).

    Aceeași cerere NEED_* de cel puțin 8 ori sau același fragment lung
    de cel puțin 8 ori = muncitorul se învârte, nu scrie. Codul normal
    (tipare scurte repetate, linii similare) nu atinge pragul.
    """
    cleaned = strip_harmony_markers(text or "")
    if len(cleaned) < 400:
        return False
    requests = re.findall(r"NEED_(?:FILE|FUNC|FACT):\s*([^\n\r`]+)", cleaned)
    if requests:
        keys = [canonical_request_key(r) for r in requests]
        if keys and max(keys.count(k) for k in set(keys)) >= 8:
            return True
    if len(cleaned) > 800 and cleaned.count(cleaned[-120:]) >= 4:
        return True
    chunk = 100
    counts: dict[str, int] = {}
    for start in range(0, len(cleaned) - chunk, 20):
        piece = cleaned[start:start + chunk]
        if piece.count("\n") > 6:
            continue
        counts[piece] = counts.get(piece, 0) + 1
        if counts[piece] >= 8:
            return True
    return False


def collapse_looped_requests(text: str) -> str:
    """Din ieșirea în buclă rămâne o singură cerere unică (PR #52)."""
    cleaned = strip_harmony_markers(text or "")
    seen: set[str] = set()
    out: list[str] = []
    for match in re.finditer(r"(NEED_(?:FILE|FUNC|FACT):\s*[^\n\r`]+)", cleaned):
        line = match.group(1).strip().strip(" ?")
        value = line.split(":", 1)[1].strip() if ":" in line else line
        key = canonical_request_key(value)
        if key in seen:
            continue
        seen.add(key)
        out.append(line)
    return "\n".join(out) if out else cleaned


_NEED_FILE_RE = re.compile(r"^\s*NEED_FILE:\s*([^\n\r`]+)", re.I)
_ASK_GEMINI_RE = re.compile(r"^\s*ASK_GEMINI:\s*(.+)", re.I | re.S)


def _parse_need_requests(lines: list[str]) -> list[str]:
    """Extrage cererile NEED_FILE din liniile date (max 4, fără duplicate, căi normalizate)."""
    out: list[str] = []
    for line in lines:
        for match in re.finditer(r"NEED_FILE:\s*([^\n\r]+)", line):
            # Cererea mixtă poate lipi un fence de cale (colors.xml```xml): tăiem la fence.
            captured = match.group(1).split("```")[0]
            for part in captured.split(","):
                req = _HARMONY_MARKER_RE.sub("", part).strip().strip("`'\" ?")
                req = re.sub(r"\s+\d+-\d+$", "", req)
                if req.lower().endswith(":full_file"):
                    req = req[:-len(":full_file")]
                if not req:
                    continue
                path_part, sep, symbol = req.partition(":")
                norm = normalize_rel(path_part)
                if not norm:
                    continue
                symbol = symbol.strip() if sep else ""
                normalized = f"{norm}:{symbol}" if symbol and re.fullmatch(r"[\w$]+", symbol) else norm
                if normalized not in out:
                    out.append(normalized)
    return out[:4]


def parse_need_files(raw: str) -> list[str]:
    """Returnează cererile `NEED_FILE: a.py, b.py:ClassName` (max 4, fără duplicate).

    Cererile mixte sunt onorate: dacă răspunsul ÎNCEPE cu linii `NEED_FILE:`
    (înainte de orice cod/fence), cererile se returnează chiar dacă urmează cod —
    modelul a cerut legitim un fișier, iar generarea reîncepe cu fișierul primit.
    Un `NEED_FILE:` apărut în mijlocul codului (după un fence sau după cod) NU e o
    cerere: răspunsul e cod, ca un fișier generat care conține literalul
    `NEED_FILE:` să nu declanșeze cereri false."""
    if not raw:
        return []
    raw = strip_harmony_markers(raw)
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    leading: list[str] = []
    for line in lines:
        if not line.strip():
            continue  # linii goale de la început / între cereri
        if _NEED_FILE_RE.match(line):
            leading.append(line)
            continue
        break  # primul conținut non-cerere: de aici încolo e cod
    if leading:
        return _parse_need_requests(leading)
    if "```" in raw:
        return []
    return _parse_need_requests(lines)

_NEED_FUNC_RE = re.compile(r"^\s*NEED_FUNC:\s*([^\n\r`]+)", re.I)


def parse_need_func(raw: str) -> list[str]:
    """Cererile `NEED_FUNC:` ale modelului către bibliotecar (PR #37).

    `NEED_FUNC: togglePlayPause` cere fișa funcției pe nume;
    `NEED_FUNC: ?cum opresc melodia` cere căutare semantică. Ca la
    NEED_FILE, doar liniile de la începutul răspunsului sunt cereri —
    un literal NEED_FUNC în mijlocul codului nu declanșează nimic.
    Cererea e gratuită și nu arde încercări: muncitorul cere fără
    rușine, bibliotecarul aduce doar esențialul."""
    if not raw:
        return []
    out: list[str] = []
    for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line.strip():
            continue
        match = _NEED_FUNC_RE.match(line)
        if not match:
            break
        request = match.group(1).strip().strip("`'\"")
        if request and request not in out:
            out.append(request)
    return out[:4]


_NEED_ANY_RE = re.compile(
    r"^\s*(NEED_FUNC|NEED_FILE|NEED_FACT):\s*([^\n\r`]+)", re.I)


def parse_need_requests_typed(raw: str) -> list[tuple[str, str]]:
    """Liniile de cerere (tip, valoare), CU duplicate (PR #41).

    Frâna are nevoie de rafala întreagă ca să numere duplicatele tăiate;
    parserele obișnuite deduplică și plafonează deja, dar în tăcere.
    Tipul contează: rafala NEED_FILE pentru simboluri (jurnalul
    2026-12-23 14:18) se frânează și se redirecționează separat.
    """
    out: list[tuple[str, str]] = []
    for line in strip_harmony_markers(raw or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        match = _NEED_ANY_RE.match(line)
        if match:
            value = match.group(2).strip().strip("`'\"")
            if value:
                out.append((match.group(1).upper(), value))
    return out


def parse_need_requests_raw(raw: str) -> list[str]:
    """Toate valorile cererilor din răspuns, CU duplicate (PR #41)."""
    return [value for _kind, value in parse_need_requests_typed(raw)]


_CODE_SUFFIXES = (".kt", ".kts", ".java", ".py", ".js", ".ts", ".cpp",
                  ".cc", ".cxx", ".h", ".hpp", ".cs", ".go", ".rs")


def classify_need_file_request(request: str,
                               index_paths: list[str]) -> dict:
    """NEED_FILE: fișier adevărat sau simbol deghizat în fișier? (PR #41)

    Cazul real (WizMusic, 2026-12-23 14:18): `NEED_FILE: 11:binding`,
    `11:binding.miniPlayPause`, `11:setupMiniPlayer`, `11:MainActivity`
    — zeci de linii pentru funcții, câmpuri binding și clase, în loc de
    cod. Un simbol nu se servește ca fișier: se redirecționează la
    NEED_FUNC (fișa funcției) sau se spune o dată că nu e în hartă.
    Secțiunile din fișiere ne-cod (`libs.versions.toml:libs`) rămân
    cereri de fișier legitime.
    Întoarce {kind: file|symbol|unknown, resolved, symbol}.
    """
    raw = (request or "").strip().replace("\\", "/").strip("`'\"")
    resolved = resolve_need_request(raw, index_paths)
    if resolved is not None:
        rel, symbol = resolved
        # Simbolul cu punct (binding.miniPlayPause) nu trece prin
        # resolve (regexul de simbol e un singur identificator): îl
        # recuperăm din cererea brută, după ultimul `:`.
        if not symbol and ":" in raw:
            tail = raw.rpartition(":")[2].strip()
            if tail and not tail.isdigit():
                symbol = tail
        if symbol and Path(rel).suffix.lower() in _CODE_SUFFIXES:
            return {"kind": "symbol", "resolved": rel, "symbol": symbol}
        return {"kind": "file", "resolved": rel, "symbol": symbol}
    # Nerezolvat: cale cu extensie/bară = fișier necunoscut; nume gol
    # sau cu punct = simbol (funcție/clasă/câmp), nu fișier.
    head = raw.rpartition(":")[2].strip() if ":" in raw else raw
    if "/" in raw or re.search(r"\.[A-Za-z]{1,5}$", head):
        return {"kind": "unknown", "resolved": "", "symbol": ""}
    return {"kind": "symbol", "resolved": "", "symbol": head or raw}


def recover_need_file_text(error_text: str) -> Optional[str]:
    """Recuperează cererea NEED_FILE dintr-o eroare Ollama de parsare tool call.

    Cazul real (WizMusic, 2026-12-20, de două ori): modelul cu gândire
    (gpt-oss) emite cererea `NEED_FILE: 11` ca tool call, Ollama o respinge
    la parsarea JSON („error parsing tool call: raw='NEED_FILE: 11\\n', err=
    invalid character 'N'..."), iar fabrica o trata ca generare eșuată,
    arzând o încercare de calitate — deși cererea era legitimă.

    Extragem textul brut din câmpul `raw='...'` al erorii, îl dezescapăm și
    îl întoarcem ca text de răspuns DOAR dacă `parse_need_files` recunoaște
    în el o cerere explicită. Textul recuperat curge apoi prin mașinăria
    NEED_FILE obișnuită (servire, deduplicare, regula „deja furnizat"),
    exact ca un răspuns normal. Fără cerere recognoscibilă întoarcem None
    și apelantul păstrează comportamentul actual (generare eșuată)."""
    if not error_text or "parsing tool call" not in error_text.lower():
        return None
    # Pe calea HTTP, eroarea vine într-un corp JSON ({"error": "..."}), unde
    # backslash-urile sunt dublate: decodăm JSON-ul întâi, ca dezescaparea
    # de mai jos să vadă textul real al erorii.
    try:
        decoded = json.loads(error_text)
    except ValueError:
        decoded = None
    if isinstance(decoded, dict) and isinstance(decoded.get("error"), str):
        error_text = decoded["error"]
    match = re.search(r"raw='((?:\\.|[^'\\])*)'", error_text, re.S)
    if match is None:
        match = re.search(r'raw="((?:\\.|[^"\\])*)"', error_text, re.S)
    if match is None:
        return None
    # Dezescapare în stil Go: întâi protejăm backslash-ul dublu, apoi
    # secvențele simple, ca un „\\n" literal să nu devină linie nouă.
    text = (match.group(1)
            .replace("\\\\", "\0")
            .replace("\\n", "\n").replace("\\r", "\r").replace("\\t", "\t")
            .replace("\\'", "'").replace('\\"', '"')
            .replace("\0", "\\"))
    # PR #41: rafala NEED_FUNC/NEED_FACT emisă ca tool call se recuperează
    # la fel — cererea e legitimă, frâna o taie la duplicate + plafon,
    # încercarea nu se arde pe o eroare de parsare Ollama.
    if not (parse_need_files(text) or parse_need_func(text)
            or parse_need_fact(text)):
        return None
    return text


def _tool_call_raw_text(error_text: str) -> Optional[str]:
    """Textul brut `raw='...'` dintr-o eroare Ollama de parsare tool call."""
    if not error_text or "parsing tool call" not in error_text.lower():
        return None
    try:
        decoded = json.loads(error_text)
    except ValueError:
        decoded = None
    if isinstance(decoded, dict) and isinstance(decoded.get("error"), str):
        error_text = decoded["error"]
    match = re.search(r"raw='((?:\\.|[^'\\])*)'", error_text, re.S)
    if match is None:
        match = re.search(r'raw="((?:\\.|[^"\\])*)"', error_text, re.S)
    if match is None:
        return None
    return (match.group(1)
            .replace("\\\\", "\0")
            .replace("\\n", "\n").replace("\\r", "\r").replace("\\t", "\t")
            .replace("\\'", "'").replace('\\"', '"')
            .replace("\0", "\\"))


def classify_tool_call_parse_error(error_text: str) -> Optional[dict]:
    """Clasifică eroarea de parsare tool-call Ollama (PR #53).

    Cazul real (main.py, 2026-12-26 09:23): după frâna de buclă (PR #52),
    muncitorul a emis gândire/plan ca tool call („We need to provide
    SEARCH/REPLACE blocks for main.py. We only have snippet..."), Ollama
    a respins-o la parsarea JSON, iar fabrica ardea încercarea 3/5 —
    deși nu era cod prost, era gândire fără cod, fără șansă proaspătă.

    Întoarce None dacă nu e eroare de parsare tool call. Altfel:
    - kind="need": cerere NEED_* explicită în raw -> text = cererea;
    - kind="patch": blocuri SEARCH/REPLACE complete în raw -> text =
      doar blocurile, recuperabile ca răspuns;
    - kind="thinking": gândire/plan fără cod -> text = "" (reluare
      proaspătă la apelant, fără arderea încercării);
    - excerpt_only: raw-ul spune că muncitorul are doar un excerpt
      (snippet/linii) și vrea tot fișierul — reluarea îi amintește
      regula simbolului curent."""
    raw = _tool_call_raw_text(error_text)
    if raw is None:
        if error_text and "parsing tool call" in error_text.lower():
            return {"kind": "thinking", "text": "", "excerpt_only": False}
        return None
    text = strip_harmony_markers(raw)
    excerpt_only = bool(re.search(
        r"only have (a )?(snippet|excerpt)|snippet lines|replace (the )?"
        r"(entire|whole) file|full file", text, re.I))
    if parse_need_files(text) or parse_need_func(text) or parse_need_fact(text):
        return {"kind": "need", "text": text, "excerpt_only": excerpt_only}
    blocks = re.findall(
        r"<<<<<<< SEARCH.*?>>>>>>> REPLACE", text, re.S)
    if blocks:
        return {"kind": "patch", "text": "\n".join(blocks),
                "excerpt_only": excerpt_only}
    return {"kind": "thinking", "text": "", "excerpt_only": excerpt_only}


def _escalation_json_content(raw: str) -> Optional[str]:
    """Conținutul complet de fișier dintr-un plic JSON de escaladare (câmpul `content`), dacă există."""
    data = _extract_json_object(raw)
    if not data:
        return None
    for key in ("content", "code", "file_content", "full_code"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def escalation_json_content(raw: str) -> Optional[str]:
    """Variantă publică: conținutul complet dintr-un plic JSON de escaladare, dacă există."""
    return _escalation_json_content(raw)


def _escalation_patch_text(data: dict[str, Any]) -> Optional[str]:
    """Textul de patch dintr-un plic JSON (`patch`/`patches`: string sau listă de blocuri/obiecte)."""
    patch = data.get("patch") or data.get("patches") or data.get("patch_blocks")
    if isinstance(patch, str) and patch.strip():
        return patch
    if isinstance(patch, list):
        blocks: list[str] = []
        for item in patch:
            if isinstance(item, str) and item.strip():
                blocks.append(item)
            elif isinstance(item, dict):
                search = item.get("search") or item.get("old") or item.get("find") or ""
                replace = item.get("replace") or item.get("new") or item.get("replacement") or ""
                if isinstance(search, str) and search:
                    blocks.append(
                        f"<<<<<<< SEARCH\n{search}\n=======\n{replace}\n>>>>>>> REPLACE")
        return "\n".join(blocks) or None
    return None


def parse_escalation_response(raw: str, rel: str = "", base_code: str = "") -> str:
    """Parsează tolerant răspunsul de escaladare Gemini în codul candidat.

    Formate acceptate (în ordinea priorității):
    (a) plic JSON (cu sau fără fence ```json) cu câmp `content` = fișierul complet;
    (b) plic JSON cu câmp `patch`/`patches` (string SEARCH/REPLACE sau listă);
    (c) comportamentul clasic: patch SEARCH/REPLACE peste `base_code`, altfel cod complet.
    Codul întors trece oricum prin sanity/validare/review la apelant."""
    raw = raw or ""
    data = _extract_json_object(raw)
    if data:
        content = _escalation_json_content(raw)
        if content:
            return extract_code(content, rel=rel) if "```" in content else sanitize_code_output(content, rel)
        patch_text = _escalation_patch_text(data)
        if patch_text:
            if base_code:
                try:
                    return apply_patches(base_code, patch_text, rel=rel)
                except PatchError:
                    return extract_code(patch_text, rel=rel)
            return extract_code(patch_text, rel=rel)
    if base_code:
        try:
            return apply_patches(base_code, raw, rel=rel)
        except PatchError:
            return extract_code(raw, rel=rel)
    return extract_code(raw, rel=rel)


def parse_ask_gemini(raw: str) -> Optional[str]:
    """Returnează întrebarea dacă modelul local a răspuns cu `ASK_GEMINI: ...`, altfel None."""
    cleaned = raw.strip()
    if len(cleaned) > 600 or "```" in cleaned:
        return None
    match = _ASK_GEMINI_RE.match(cleaned)
    return match.group(1).strip() if match else None

def list_ollama_models(base_url: str = OLLAMA_URL) -> list[str]:
    """Returnează lista modelelor instalate local în Ollama."""
    try:
        response = requests.get(f"{base_url.rstrip('/')}/api/tags", timeout=3)
        response.raise_for_status()
        return [m.get("name", "") for m in response.json().get("models", []) if m.get("name")]
    except (requests.RequestException, ValueError):
        return []


def select_worker_model(primary_model: str, installed_models: list[str], is_patch: bool,
                        attempt: int, estimated_lines: int, has_dependencies: bool,
                        hybrid_enabled: bool = False) -> str:
    """Mod hibrid: modelul rapid (7B) doar pentru sarcini simple la prima încercare.

    Hibridul e OPT-IN: fără hybrid_enabled=True (bifa utilizatorului), modelul
    ales de utilizator din UI e respectat întotdeauna. Cu hibridul activat,
    7B e folosit exclusiv dacă e instalat local ȘI (patch pe fișier ≤120 de linii
    SAU fișier nou ≤60 de linii fără dependențe). Orice refacere (attempt ≥ 2),
    fișier mare sau cu dependențe rămâne pe modelul principal (corectitudinea bate viteza).
    """
    if not hybrid_enabled:
        return primary_model
    if attempt != 1:
        return primary_model
    installed = set(installed_models or [])
    if QWEN_FAST_MODEL not in installed and f"{QWEN_FAST_MODEL}:latest" not in installed:
        return primary_model
    if is_patch and estimated_lines <= 120:
        return QWEN_FAST_MODEL
    if not is_patch and estimated_lines <= 60 and not has_dependencies:
        return QWEN_FAST_MODEL
    return primary_model


def _estimated_lines(contract: Optional[dict], previous_code: Optional[str]) -> int:
    """Estimarea mărimii fișierului pentru alegerea modelului (linii)."""
    if previous_code:
        return len(previous_code.splitlines())
    if contract:
        try:
            est = int(contract.get("estimated_lines") or 0)
        except (TypeError, ValueError):
            est = 0
        if est > 0:
            return est
        exports = contract.get("exports") or []
        if exports:
            return len(exports) * 20
    return 80


def _export_symbol_name(export: str) -> str:
    """Numele simbolului dintr-o semnătură de export (def/fun/class/... sau nume(...))."""
    m = re.search(r"(?:def|fun|function|class|interface|struct)\s+(\w+)", export or "")
    if m:
        return m.group(1)
    m = re.search(r"\b(\w+)\s*\(", export or "")
    return m.group(1) if m else (export or "").strip()[:60]


_INCREMENT_DEF_RE = re.compile(
    r"^\s*(?:async\s+)?(?:def|class|fun|function|interface|struct|enum)\s+(\w+)")


# --------------------------------------------------------------------------- #
# Excerpt exact al fișierului curent pentru sarcinile de patch (PR #33).
# Cazul real (WizMusic, 2026-12-21): fișierul curent era tăiat din mijloc
# (_clip_middle) când promptul era mare, modelul nu vedea onCreate și îl
# ghicea („We don't have full file. But we can guess onCreate..."), producând
# SEARCH-uri inventate. Excerptul arată harta fișierului + antetul + corpurile
# verbatim ale funcțiilor atinse de sarcină; nicio funcție nu e tăiată la
# jumătate — cele care nu încap sunt numite, nu prescurtate.
# --------------------------------------------------------------------------- #

_CLASS_DECL_LINE_RE = re.compile(
    r"\b(class|interface|object|struct|enum(?:\s+class)?)\s+([A-Za-z_]\w*)")
_PY_CLASS_LINE_RE = re.compile(r"^(\s*)class\s+([A-Za-z_]\w*)")


def _file_map_entries(rel: str, code: str) -> list[dict]:
    """Harta fișierului: clase + funcții cu intervalele lor de linii (1-indexate).

    Fiecare intrare: {name, kind, start, end}. Funcțiile vin din
    `_function_bodies` (aceeași extracție ca plasele locale); clasele se
    măsoară pe adâncimea acoladelor (sau indentare la Python)."""
    lines = (code or "").replace("\r\n", "\n").split("\n")
    suffix = Path(rel).suffix.lower()
    entries: list[dict] = []
    for name, body, start in _function_bodies(code, rel):
        entries.append({"name": name, "kind": "function", "start": start,
                        "end": start + len(body.split("\n")) - 1})
    if suffix == ".py":
        for idx, line in enumerate(lines):
            m = _PY_CLASS_LINE_RE.match(line)
            if not m:
                continue
            base_indent = len(m.group(1))
            end = len(lines)
            for j in range(idx + 1, len(lines)):
                if lines[j].strip() and (len(lines[j]) - len(lines[j].lstrip(" "))) <= base_indent:
                    end = j
                    break
            entries.append({"name": m.group(2), "kind": "class",
                            "start": idx + 1, "end": end})
    elif suffix in (".kt", ".java", ".js", ".ts", ".kts",
                    ".cpp", ".cc", ".cxx", ".h", ".hpp"):
        depth = 0
        idx = 0
        while idx < len(lines):
            line = lines[idx]
            m = _CLASS_DECL_LINE_RE.search(line)
            if m and not line.lstrip().startswith(("//", "*", "/*")):
                base_depth = depth
                start = idx
                opened = False
                while idx < len(lines):
                    depth += lines[idx].count("{") - lines[idx].count("}")
                    if "{" in lines[idx]:
                        opened = True
                    idx += 1
                    if opened and depth <= base_depth:
                        break
                    if not opened and idx - start > 12:
                        break
                entries.append({"name": m.group(2), "kind": m.group(1).split()[0],
                                "start": start + 1, "end": idx})
                continue
            depth += line.count("{") - line.count("}")
            idx += 1
    entries.sort(key=lambda e: (e["start"], e["end"]))
    return entries


def _excerpt_map_text(entries: list[dict]) -> str:
    lines = ["File map (every class/function with its exact lines):"]
    for e in entries:
        lines.append(f"  - {e['name']} [{e['kind']}] (liniile {e['start']}–{e['end']})")
    return "\n".join(lines)


def _excerpt_header(lines: list[str], first_start: int, budget: int) -> str:
    """Antetul fișierului (pachet/importuri/declarații înainte de prima funcție).

    Întreg, dacă încape; altfel începutul + sfârșitul antetului, cu marker
    explicit de omisiune — declarațiile de proprietăți chiar înainte de
    prima funcție (zona reală a patch-ului eșuat la WizMusic) rămân vizibile."""
    if first_start <= 1 or budget <= 0:
        return ""
    header_lines = lines[:first_start - 1]
    text = "\n".join(header_lines)
    if len(text) <= budget:
        return text
    keep = 30
    if len(header_lines) <= 2 * keep:
        return text
    omitted = len(header_lines) - 2 * keep
    return ("\n".join(header_lines[:keep])
            + f"\n# --- [{omitted} linii de antet omise] ---\n"
            + "\n".join(header_lines[-keep:]))


def _touched_functions(entries: list[dict], lines: list[str],
                       focus_text: str) -> list[dict]:
    """Funcțiile atinse de sarcină, în ordinea relevanței (nume numit > suprapunere)."""
    focus_ids = set(re.findall(r"[A-Za-z_]\w*", focus_text or ""))
    if not focus_ids:
        return []
    scored: list[tuple[int, int, dict]] = []
    for pos, entry in enumerate(entries):
        if entry["kind"] != "function":
            continue
        body = "\n".join(lines[entry["start"] - 1:entry["end"]])
        body_ids = set(re.findall(r"[A-Za-z_]\w*", body))
        overlap = len((body_ids & focus_ids) - {entry["name"]})
        name_hit = entry["name"] in focus_ids
        if not name_hit and overlap < 3:
            continue
        scored.append(((10 if name_hit else 0) + min(overlap, 6), -pos, entry))
    scored.sort(key=lambda t: (-t[0], -t[1]))
    return [entry for _score, _negpos, entry in scored]


def _exact_excerpt(rel: str, code: str, focus_text: str, budget: int) -> str:
    """Excerpt exact al fișierului curent pentru o sarcină de patch (PR #33).

    Harta fișierului + antetul + corpurile verbatim ale funcțiilor atinse de
    sarcină (numite în cerințe/feedback/contract). Nicio funcție nu e tăiată
    la jumătate: cele atinse care nu încap în buget sunt numite într-o notă,
    ca modelul să le ceară prin NEED_FILE în loc să le ghicească. Fără funcții
    detectate (XML/TOML/Gradle), excerptul e ferestre exacte în jurul liniilor
    care numesc identificatorii sarcinii."""
    lines = (code or "").replace("\r\n", "\n").split("\n")
    entries = _file_map_entries(rel, code)
    budget = max(1200, budget)
    if not entries:
        return _excerpt_windows(lines, focus_text, budget)
    parts: list[str] = [_excerpt_map_text(entries)]
    used = len(parts[0])
    functions = [e for e in entries if e["kind"] == "function"]
    first_start = min((e["start"] for e in functions), default=entries[0]["start"])
    header = _excerpt_header(lines, first_start, min(3000, budget // 3))
    if header:
        parts.append(f"# --- antet (liniile 1–{first_start - 1}) ---\n{header}")
        used += len(parts[-1]) + 2
    touched = _touched_functions(entries, lines, focus_text)
    if not touched and functions:
        touched = functions[:1]
    shown: list[str] = []
    omitted: list[str] = []
    for entry in touched:
        body = "\n".join(lines[entry["start"] - 1:entry["end"]])
        block = f"# --- {entry['name']} (liniile {entry['start']}–{entry['end']}) ---\n{body}"
        if shown and used + len(block) + 2 > budget:
            omitted.append(entry["name"])
            continue
        parts.append(block)
        used += len(block) + 2
        shown.append(entry["name"])
    if omitted:
        parts.append(
            "# --- Touched functions not shown verbatim (budget): "
            + ", ".join(omitted)
            + ". Request them with NEED_FILE: <n>:<Symbol> before editing them; "
              "never guess their text. ---")
    return "\n\n".join(parts)


def _excerpt_windows(lines: list[str], focus_text: str, budget: int) -> str:
    """Ferestre exacte în jurul liniilor care numesc sarcina (fișiere fără funcții)."""
    focus_ids = set(re.findall(r"[A-Za-z_]\w*", focus_text or ""))
    parts: list[str] = []
    head = "\n".join(lines[:30])
    parts.append(f"# --- început (liniile 1–{min(30, len(lines))}) ---\n{head}")
    used = len(parts[0])
    if focus_ids:
        hits = [i for i, line in enumerate(lines)
                if any(re.search(rf"\b{re.escape(tok)}\b", line) for tok in focus_ids)]
        windows: list[tuple[int, int]] = []
        for hit in hits:
            start, end = max(0, hit - 6), min(len(lines), hit + 7)
            if windows and start <= windows[-1][1]:
                windows[-1] = (windows[-1][0], max(windows[-1][1], end))
            else:
                windows.append((start, end))
        for start, end in windows:
            if start < 30:
                continue
            block = (f"# --- liniile {start + 1}–{end} ---\n"
                     + "\n".join(lines[start:end]))
            if used + len(block) + 2 > budget:
                break
            parts.append(block)
            used += len(block) + 2
    return "\n\n".join(parts)


def _excerpt_for_failed_search(rel: str, code: str, search_block: str,
                               budget: int = 6000) -> str:
    """Excerptul exact al zonei vizate de un SEARCH eșuat (PR #33).

    Zona e funcția cu cea mai mare suprapunere de linii cu SEARCH-ul eșuat
    (la egalitate, funcția numită în SEARCH; altfel prima funcție). Modelul
    primește textul adevărat al zonei și copiază SEARCH-ul din el, în loc să
    ghicească din nou."""
    lines = (code or "").replace("\r\n", "\n").split("\n")
    entries = _file_map_entries(rel, code)
    functions = [e for e in entries if e["kind"] == "function"]
    if not functions:
        return _excerpt_windows(lines, search_block, budget)
    search_lines = {ln.rstrip() for ln in (search_block or "").split("\n") if ln.strip()}
    best: Optional[dict] = None
    best_key: tuple[int, int] = (-1, -1)
    for pos, entry in enumerate(functions):
        body_lines = {ln.rstrip() for ln in lines[entry["start"] - 1:entry["end"]] if ln.strip()}
        overlap = len(body_lines & search_lines)
        named = 1 if re.search(rf"\b{re.escape(entry['name'])}\b", search_block or "") else 0
        key = (overlap, named)
        if key > best_key:
            best_key = key
            best = entry
    assert best is not None
    parts = [_excerpt_map_text(entries)]
    first_start = min(e["start"] for e in functions)
    header = _excerpt_header(lines, first_start, min(2000, budget // 3))
    if header:
        parts.append(f"# --- antet (liniile 1–{first_start - 1}) ---\n{header}")
    body = "\n".join(lines[best["start"] - 1:best["end"]])
    parts.append(f"# --- {best['name']} (liniile {best['start']}–{best['end']}) ---\n{body}")
    return "\n\n".join(parts)


def _mismatch_retry_note(exc: PatchMismatchError) -> str:
    """Nota de reîncercare după un SEARCH nepotrivit: excerptul exact decide."""
    if exc.kind == "ambiguous":
        return (
            f"Your SEARCH block matched the current file more than once ({exc}). "
            "The EXACT current text of the zone you tried to edit is shown below. "
            "Copy SEARCH lines ONLY from that exact text, character for character, "
            "and include enough surrounding exact lines to make the block unique. "
            "Return ONLY SEARCH/REPLACE blocks.")
    return (
        f"Your SEARCH block did not match the current file ({exc}). "
        "Do NOT guess the file content. The EXACT current text of the zone you "
        "tried to edit is shown below — copy SEARCH lines ONLY from that exact "
        "text, character for character, including indentation. "
        "Return ONLY SEARCH/REPLACE blocks.")


def _increment_file_view(rel: str, code: str, current_symbol: str, limit: int = 18000) -> str:
    """Fișierul curent pentru promptul de increment — modelul îl recitește înainte de fiecare piesă.

    Întreg, dacă încape în buget; altfel antetul + semnăturile părților deja scrise +
    corpul stub-ului curent (ca modelul să vadă ce există fără să repete linii)."""
    if len(code) <= limit:
        return code
    lines = code.splitlines()
    header: list[str] = []
    sig_lines: list[str] = []
    stub_block: list[str] = []
    in_stub = False
    stub_indent = 0
    for line in lines:
        m = _INCREMENT_DEF_RE.match(line)
        indent = len(line) - len(line.lstrip())
        if m:
            sig_lines.append(line.rstrip())
            if m.group(1) == current_symbol:
                in_stub = True
                stub_indent = indent
                stub_block = [line]
                continue
            if in_stub and indent <= stub_indent:
                in_stub = False
        elif in_stub:
            if line.strip() and indent <= stub_indent and not line.lstrip().startswith(("@", "#")):
                in_stub = False
            else:
                stub_block.append(line)
                continue
        if not sig_lines and len(header) < 40:
            header.append(line)
    # Stub-ul simbolului curent intră ÎNTREG (PR #33): tăierea din mijloc l-ar
    # face pe model să ghicească exact textul pe care trebuie să-l înlocuiască.
    # La depășirea bugetului se renunță la semnături de la coadă, nu la stub.
    header_text = "\n".join(header)
    stub_text = "\n".join(stub_block)
    sigs = list(sig_lines)
    while True:
        parts: list[str] = []
        if header_text:
            parts.append(header_text)
        if sigs:
            parts.append("# --- semnături (părți deja scrise) ---\n" + "\n".join(sigs))
        if stub_text:
            parts.append("# --- stub-ul simbolului curent ---\n" + stub_text)
        text = "\n\n".join(parts)
        if len(text) <= limit or not sigs:
            return text
        sigs.pop()


# --------------------------------------------------------------------------- #
# Memoria gândirii distilate (PR #34, ideea lui Liviu: „atunci cand gandeste,
# sa salveze ceea ce a gandit si sa se foloseasca de ceea ce a gandit")
# --------------------------------------------------------------------------- #
# Gândirea internă a modelului local se arunca după fiecare apel: încercarea
# următoare re-deriva aceleași decizii (structura fișierului, metodele vecine
# folosite, ordinea legăturilor) și uneori ghicea ce deja stabilise. Fabrica
# salvează acum un plan scurt de decizii distilat din gândire, per fișier, și
# îl reinjectează la încercările următoare. Gândirea brută NU se salvează și
# NU se reinjectează: doar deciziile, plafonate, cu igienă — deciziile
# contrazise de review sau de plasele locale se marchează respinse și nu se
# mai reinjectează; semnăturile reale și review-ul bat planul.

THINKING_PLAN_MAX_DECISIONS = 12
THINKING_PLAN_CHAR_LIMIT = 1500

_PLAN_LINE_RE = re.compile(r"^\s*(?:PLAN|Plan|DECIZIE|Decizie|DECISION|Decision)\s*[:\-]\s*(.+)$")
_DECISION_VERB_RE = re.compile(
    r"\b(use|using|call|calls|wire|connect|set|add|implement|create|invoke|"
    r"wrap|handle|guard|protect|comes|get|fetch|load|show|display|must|should|"
    r"folosesc|folosim|chem|cheama|leg|conectez|adaug|pun|implementez|creez|"
    r"trebuie|vine|iau|arat)\b",
    re.IGNORECASE)
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+|[A-Z][A-Za-z0-9]+[A-Z][A-Za-z0-9]*|`[^`]{2,60}`")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*•]|\d{1,2}[.)])\s+(.+)$")
_NOT_CALL_RE = re.compile(r"Do NOT call\s+`?([A-Za-z_][A-Za-z0-9_.]*)", re.IGNORECASE)
_NOT_EXIST_RE = re.compile(
    r"`?([A-Za-z_][A-Za-z0-9_.]*)\s*(?:\(\))?\s*(?:does not exist|nu exist[ăa]|inexistent)",
    re.IGNORECASE)
_PEER_CALL_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*)\.([a-zA-Z_][A-Za-z0-9_]*)\s*\(")


def _clean_decision(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip(" \t-*•`")
    return cleaned[:180].strip()


def _decision_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())[:60]


def distill_thinking_plan(thinking: str, limit: int = THINKING_PLAN_MAX_DECISIONS) -> list[str]:
    """Distilează deciziile din gândirea brută a modelului (determinist).

    Preferă liniile marcate PLAN:/Decizie:; altfel ia propozițiile de decizie
    (verb de decizie + identificator) și itemii de listă cu identificatori.
    Fără gândire (model fără câmp thinking) întoarce [] — comportamentul
    rămâne cel de azi."""
    text = str(thinking or "")
    if not text.strip():
        return []
    marked: list[str] = []
    derived: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _PLAN_LINE_RE.match(line)
        if m:
            marked.append(_clean_decision(m.group(1)))
            continue
        item = _LIST_ITEM_RE.match(line)
        candidate = _clean_decision(item.group(1) if item else line)
        if not (15 <= len(candidate) <= 200):
            continue
        if _IDENTIFIER_RE.search(candidate) and (item or _DECISION_VERB_RE.search(candidate)):
            derived.append(candidate)
    decisions: list[str] = []
    seen: set[str] = set()
    for cand in marked + derived:
        if not cand or len(cand) < 8:
            continue
        key = _decision_key(cand)
        if key in seen:
            continue
        seen.add(key)
        decisions.append(cand)
        if len(decisions) >= limit:
            break
    return decisions


def plan_contradicted_identifiers(feedback: str) -> set[str]:
    """Identificatorii declarați greșiți de review/plase („Do NOT call X",
    „X does not exist") — deciziile care îi numesc nu se mai reinjectează."""
    text = str(feedback or "")
    names: set[str] = set()
    for pattern in (_NOT_CALL_RE, _NOT_EXIST_RE):
        for m in pattern.finditer(text):
            name = m.group(1).strip("`")
            names.add(name)
            names.add(name.rsplit(".", 1)[-1])
    return {n for n in names if n}


def _decision_mentions(decision: str, identifiers: set[str]) -> bool:
    if not identifiers:
        return False
    tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_.]*", decision or ""))
    tokens |= {t.rsplit(".", 1)[-1] for t in list(tokens)}
    return bool(tokens & identifiers)


def merge_thinking_plan(plan: Optional[dict], new_decisions: list[str],
                        source: str = "thinking", attempt: int = 1,
                        contradicted: Optional[set[str]] = None,
                        rel: str = "") -> dict:
    """Îmbină decizii noi în planul fișierului, cu igienă și plafon.

    Deciziile contrazise se marchează respinse (rămân în istoric, nu se
    reinjectează); deciziile noi identice cu unele respinse nu reînvie."""
    merged = dict(plan or {})
    entries: list[dict] = [dict(e) for e in (merged.get("decisions") or []) if isinstance(e, dict)]
    contradicted = contradicted or set()
    for entry in entries:
        if entry.get("status") == "active" and _decision_mentions(str(entry.get("text", "")), contradicted):
            entry["status"] = "rejected"
    known = {_decision_key(str(e.get("text", ""))): e for e in entries}
    for text in new_decisions or []:
        cleaned = _clean_decision(text)
        if not cleaned:
            continue
        key = _decision_key(cleaned)
        if key in known:
            continue
        status = "rejected" if _decision_mentions(cleaned, contradicted) else "active"
        entry = {"text": cleaned, "status": status, "source": source, "attempt": int(attempt or 1)}
        entries.append(entry)
        known[key] = entry
    # Plafon: păstrăm cele mai recente decizii active + istoricul respins scurt.
    active = [e for e in entries if e.get("status") == "active"]
    rejected = [e for e in entries if e.get("status") != "active"]
    entries = rejected[-6:] + active[-THINKING_PLAN_MAX_DECISIONS:]
    merged.update({"file": rel or merged.get("file", ""), "attempt": int(attempt or 1),
                   "decisions": entries})
    return merged


def render_thinking_plan(plan: Optional[dict], focus_text: str = "",
                         char_limit: int = THINKING_PLAN_CHAR_LIMIT) -> str:
    """Textul planului pentru prompt: doar decizii active, cele despre zona
    atinsă întâi, plafonat ca mărime. Gol dacă planul nu are decizii active."""
    entries = [e for e in ((plan or {}).get("decisions") or [])
               if isinstance(e, dict) and e.get("status") == "active" and str(e.get("text", "")).strip()]
    if not entries:
        return ""
    focus_tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", focus_text or ""))
    def _relevant(entry: dict) -> int:
        tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", str(entry.get("text", ""))))
        return 0 if tokens & focus_tokens else 1
    ordered = sorted(entries, key=_relevant)
    lines: list[str] = []
    total = 0
    for entry in ordered:
        line = f"- {entry['text']}"
        if total + len(line) + 1 > char_limit and lines:
            break
        lines.append(line)
        total += len(line) + 1
    return "\n".join(lines)


def decisions_from_code(code: str, limit: int = 8) -> list[str]:
    """Decizii extrase determinist dintr-o reparație acceptată (ex. Gemini):
    chemările reale către vecini devin decizii ale planului."""
    decisions: list[str] = []
    seen: set[str] = set()
    for m in _PEER_CALL_RE.finditer(code or ""):
        call = f"{m.group(1)}.{m.group(2)}"
        if call in seen:
            continue
        seen.add(call)
        decisions.append(f"Folosește {call}(...) — din reparația acceptată")
        if len(decisions) >= limit:
            break
    return decisions


class QwenWorker:
    """Scrie cod prin Ollama, cu streaming live și suport pentru Stop."""

    # Valori implicite la nivel de clasă: obiectele construite fără __init__
    # (teste, unpickle) nu trebuie să pice pe atributele de stare ale ultimului apel.
    last_truncated = False
    last_looped = False
    last_empty = False
    last_model_used = ""

    def __init__(self, base_url: str = OLLAMA_URL, model: str = QWEN_MODEL, num_thread: int = 0,
                 on_log: Optional[Callable[[str], None]] = None,
                 hybrid_enabled: bool = False,
                 model_overrides: Optional[dict] = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        # Modelul efectiv folosit la ultimul apel (poate fi cel rapid în
        # modul hibrid): textele de jurnal/eroare îl numesc pe acesta.
        self.last_model_used = model
        self.num_thread = num_thread
        self.on_log = on_log
        # Hibridul (7B pentru sarcini simple) e opt-in: implicit modelul ales de utilizator e respectat mereu.
        self.hybrid_enabled = hybrid_enabled
        # Setările utilizatorului din panoul „Setări model", per nume de
        # model: bat profilul familiei (alegerea explicită nu se suprascrie).
        self.model_overrides: dict = dict(model_overrides or {})
        self.last_truncated = False
        self.last_looped = False
        self.last_empty = False
        self._installed_cache: Optional[list[str]] = None  # None = încă neinterogat
        # PR #34 — memoria gândirii distilate: gândirea ultimului apel (brută,
        # doar în memorie) și cârligele de stocare per fișier, setate de worker
        # (app.py le leagă de .autodev/thinking/). Fără cârlige, planurile trăiesc
        # în memoria procesului — comportamentul de azi rămâne neschimbat.
        self.last_thinking = ""
        self._thinking_parts: list[str] = []
        self.plan_load: Optional[Callable[[str], Optional[dict]]] = None
        self.plan_save: Optional[Callable[[str, dict], None]] = None
        self._plans_memory: dict[str, dict] = {}

    def _label(self, model: Optional[str] = None) -> str:
        """Eticheta modelului pentru texte vizibile: cel efectiv folosit."""
        return local_model_label(
            model or getattr(self, "last_model_used", "") or getattr(self, "model", ""))

    # ----- alegerea modelului (mod hibrid 14B/7B) -------------------------- #
    def _installed_models(self) -> list[str]:
        """Modelele instalate în Ollama, interogate o singură dată și cache-uite.

        La eșec de rețea întoarce [] → modul hibrid rămâne oprit (doar modelul principal).
        """
        if self._installed_cache is None:
            self._installed_cache = list_ollama_models(self.base_url)
        return self._installed_cache

    def _pick_model(self, *, is_patch: bool, attempt: int, estimated_lines: int,
                    has_dependencies: bool) -> str:
        if not getattr(self, "hybrid_enabled", False):
            # Fără bifa utilizatorului, modelul selectat din UI e respectat întotdeauna
            # (nici măcar nu interogăm Ollama pentru lista de modele).
            return self.model
        model = select_worker_model(self.model, self._installed_models(), is_patch,
                                    attempt, estimated_lines, has_dependencies,
                                    hybrid_enabled=True)
        if model != self.model and self.on_log is not None:
            self.on_log(
                f"⚡ Model rapid {model} pentru sarcina simplă "
                f"(încercarea {attempt}, ~{estimated_lines} linii)."
            )
        return model

    def _effective_profile(self, model: str):
        """Profilul familiei + setările utilizatorului pentru modelul dat."""
        all_overrides = getattr(self, "model_overrides", None) or {}
        return profile_for(model).with_overrides(all_overrides.get(model))

    def _mode_kwargs(self, is_patch: bool, model: Optional[str] = None) -> dict:
        """Opțiuni Ollama per mod și per profil de model (model_rules.py).

        Patch = context/temperatură mici; scriere = valori complete. Valorile
        vin din profilul efectiv al modelului folosit (familie + setările
        utilizatorului din panou, inclusiv pentru modelul rapid hibrid), ca
        orice model să lucreze sub aceleași reguli.
        """
        return self._effective_profile(model or self.model).mode_kwargs(is_patch)

    def check_available(self) -> Optional[str]:
        """Returnează un mesaj de eroare dacă Ollama/modelul nu sunt disponibile, altfel None."""
        try:
            response = requests.get(f"{self.base_url}/api/tags", timeout=5)
            response.raise_for_status()
            names = [m.get("name", "") for m in response.json().get("models", [])]
        except (requests.RequestException, ValueError) as exc:
            return f"Ollama nu răspunde la {self.base_url}: {exc}. Pornește-l cu `ollama serve`."
        if self.model not in names and f"{self.model}:latest" not in names:
            return f"Modelul {self.model} nu este descărcat. Rulează: ollama pull {self.model}"
        return None

    def unload(self) -> None:
        """Eliberează imediat modelele din memoria RAM/VRAM a Ollama (keep_alive: 0)."""
        models = {self.model}
        if getattr(self, "hybrid_enabled", False) and self._installed_cache and QWEN_FAST_MODEL in self._installed_cache:
            models.add(QWEN_FAST_MODEL)
        for model in models:
            try:
                requests.post(
                    f"{self.base_url}/api/generate",
                    json={"model": model, "keep_alive": 0},
                    timeout=5,
                )
            except requests.RequestException:
                pass

    # ----- prompt ---------------------------------------------------------- #
    def build_prompt(self, rel: str, description: str, requirements: str, project_type: str,
                     project_files: Optional[list[str]] = None,
                     context: Optional[dict[str, str]] = None,
                     project_map: Optional[str] = None,
                     previous_code: Optional[str] = None,
                     feedback: Optional[str] = None,
                     allow_need_file: bool = True,
                     allow_ask_gemini: bool = True,
                     force_full: bool = False,
                     contract: Optional[dict] = None,
                     extra_excerpt: Optional[str] = None,
                     thinking_plan: Optional[str] = None,
                     easy_help: Optional[str] = None) -> tuple[str, str]:
        """Construiește (system, prompt) încadrat în QWEN_PROMPT_CHAR_BUDGET."""
        is_edit = use_patch_mode(previous_code) and not force_full
        system_prompt = QWEN_EDIT_SYSTEM if is_edit else QWEN_SYSTEM
        if not allow_need_file:
            system_prompt = "\n".join(
                line for line in system_prompt.splitlines() if "NEED_FILE:" not in line
            )
        if not allow_ask_gemini:
            system_prompt = "\n".join(
                line for line in system_prompt.splitlines() if "ASK_GEMINI:" not in line
            )

        requirements = _clip(requirements, QWEN_PROMPT_CHAR_BUDGET // 3)
        head = f"Project type: {project_type}\nFile to write: {rel}\nRole: {description}\n\nRequirements:\n{requirements}\n"
        if is_python_android(project_type):
            head += "\n" + _py_android_worker() + "\n"
        contract_text = format_contract_compact(contract)
        if contract_text:
            head += f"\n{_clip(contract_text, 3000)}\n"
        if project_files:
            index_text = format_file_index(build_file_index(project_files, project_type))
            head += (
                "\nProject file index (request missing files BY NUMBER, e.g. NEED_FILE: 3):\n"
                f"{index_text}\n"
            )
        if project_map:
            head += f"\nProject signatures map (other files):\n{_clip_signature_blocks(project_map, 2500)}\n"
        head += (
            "\nCross-file ground truth: the real signatures in the context files and the "
            "project signatures map OVERRIDE any peer method name mentioned in the "
            "requirements or contract. If a named peer method does not exist there, call "
            "the real method that fulfills the intent — never call the absent name. "
            "Your OWN exports from the contract remain mandatory, with exact signatures.\n"
        )
        # PR #35: fișa de fapte API a bibliotecilor externe atinse de sarcină
        # intră în fiecare prompt (generare, reparație, audit) — faptele din
        # promptul inițial nu ajungeau în sarcinile de reparație, iar modelul
        # inventa parametri (stringCallback pe YoutubeDL.execute).
        api_facts = external_api_facts_for(
            rel, previous_code or "", requirements, description, contract_text)
        if api_facts:
            head += f"\n{api_facts}\n"
        # PR #39: ajutorul ușor (exemplu confirmat + schelet preumplut +
        # dicționar de nume), în engleză, plafonat — munca de arhitect o
        # face fabrica, muncitorul doar scrie.
        if easy_help:
            head += f"\n{_clip(easy_help, 6000)}\n"
        # PR #40: lecția școlii (limbajul fișierului) + micro-contractul
        # operațional (G6) + Gotcha Cards relevante (G7), în engleză.
        school_bits = [b for b in (lesson_block(rel, project_type),
                                   micro_contract(rel, requirements),
                                   gotcha_cards_for(rel, requirements,
                                                    previous_code or ""))
                       if b]
        if school_bits:
            head += "\n" + "\n\n".join(school_bits) + "\n"

        no_need_note = (
            ""
            if (allow_need_file or allow_ask_gemini)
            else " Do NOT reply with NEED_FILE or ASK_GEMINI; write the code now."
        )
        footer = (
            f"\nReturn ONLY SEARCH/REPLACE blocks to update {rel}.{no_need_note}"
            if is_edit
            else f"\nReturn ONLY the complete content of {rel} in a single fenced code block.{no_need_note}"
        )

        budget = QWEN_PROMPT_CHAR_BUDGET - len(system_prompt) - len(head) - len(footer) - 200
        feedback_text = ""
        if feedback:
            feedback_text = "\nReview notes to apply (mandatory):\n" + _clip(feedback, max(500, min(3000, budget // 4))) + "\n"
            budget -= len(feedback_text)
        previous_text = ""
        if previous_code:
            # Fișierul curent întreg cât timp încape în 75% din bugetul rămas (esențial pentru patch).
            prev_limit = max(1000, int(budget * 0.75))
            if is_edit and len(previous_code) > prev_limit:
                # PR #33: în modul patch nu tăiem fișierul din mijloc (modelul
                # ghicea zona lipsă — cazul real onCreate). Excerptul exact
                # arată harta + antetul + funcțiile atinse, verbatim, cu liniile.
                focus_text = requirements + "\n" + (feedback or "") + "\n" + contract_text
                prev_body = _exact_excerpt(rel, previous_code, focus_text, prev_limit)
                label = ("Current version of the file (EXACT excerpt: the map lists every "
                         "function with its lines; copy SEARCH text ONLY from the verbatim "
                         "blocks below — never guess file content you cannot see):")
            else:
                label = ("Current version of the file:" if is_edit else
                         "Previous version (faulty). Rewrite the WHOLE file from scratch and fix the issues. "
                         "Do NOT output a diff or SEARCH/REPLACE blocks:")
                prev_body = previous_code if len(previous_code) <= prev_limit else _clip_middle(previous_code, prev_limit)
            previous_text = f"\n{label}\n```\n{prev_body}\n```\n"
            budget -= len(previous_text)
        excerpt_text = ""
        if extra_excerpt:
            excerpt_text = (
                "\nExact current text of the zone to edit (copy SEARCH lines ONLY from here):\n"
                f"```\n{extra_excerpt}\n```\n")
            budget -= len(excerpt_text)
        # PR #34: planul de gândire salvat intră DUPĂ excerptul exact (excerptul
        # are prioritate în buget); planul se scurtează la ce rămâne, plafonat.
        plan_text = ""
        if thinking_plan:
            plan_body = _clip(thinking_plan, max(0, min(THINKING_PLAN_CHAR_LIMIT, budget - 400)))
            if len(plan_body.strip()) >= 40:
                plan_text = (
                    "\nYour saved thinking plan for this file (decisions you already "
                    "made — start from them and write the code directly; real "
                    "signatures and review notes override the plan):\n"
                    f"{plan_body}\n")
                budget -= len(plan_text)
        context_text = ""
        for path, code in (context or {}).items():
            if budget < 400:
                break
            part_limit = max(400, min(CONTEXT_CHAR_BUDGET, budget - 100))
            chunk = f"\nOther project file {path}:\n```\n{_clip(code, part_limit)}\n```\n"
            context_text += chunk
            budget -= len(chunk)
        return system_prompt, head + context_text + previous_text + excerpt_text + plan_text + feedback_text + footer
    # ----- generare -------------------------------------------------------- #
    def generate(self, system: str, prompt: str, on_token: Optional[Callable[[str], None]] = None,
                 cancel: Optional[threading.Event] = None,
                 temperature: Optional[float] = None, num_ctx: Optional[int] = None,
                 num_predict: Optional[int] = None, model: Optional[str] = None) -> str:
        """Un apel Ollama, cu scară anti-trunchiere în interior.

        Trunchierea (răspuns tăiat de limita num_predict) și răspunsul gol
        (gândirea a consumat bugetul fără cod, închis uneori cu „stop")
        sunt eșecuri de buget, nu de calitate: gândirea internă și codul împart același buget de
        ieșire. De aceea, la trunchiere, ACELAȘI apel se reîncearcă fără
        arderea unei încercări din cele 5: întâi cu efortul de gândire
        coborât o treaptă (high→medium→low, maxim 2 reîncercări), apoi o
        ultimă reîncercare cu gândirea oprită și bugetul de ieșire mărit
        ×1,5 (plafonat la ce încape în context). Modelele fără gândire
        primesc doar treapta de buget mărit, o dată. Setările salvate ale
        utilizatorului nu se modifică — scara coboară efortul doar pentru
        apelul curent. Doar dacă toate treptele trunchiază, apelantul
        primește textul trunchiat (last_truncated=True) și arde o singură
        încercare, ca până acum.
        """
        _check_cancel(cancel)
        used_model = model or self.model
        self.last_model_used = used_model
        profile = self._effective_profile(used_model)
        overrides = (getattr(self, "model_overrides", None) or {}).get(used_model)
        log_key = (used_model, json.dumps(overrides or {}, sort_keys=True))
        if getattr(self, "_profile_logged_key", None) != log_key:
            self._profile_logged_key = log_key
            if self.on_log is not None:
                self.on_log(profile.describe(used_model, custom=bool(overrides)))
        temperature = profile.temp_full if temperature is None else temperature
        num_ctx = profile.num_ctx if num_ctx is None else num_ctx
        num_predict = profile.num_predict if num_predict is None else num_predict
        # Estimare conservatoare (~3 caractere/token pentru cod): dacă promptul + predicția
        # depășesc contextul cerut (patch pe fișier mare), urcăm la contextul complet, ca
        # Ollama să nu taie promptul și să piardă sistemul/contractul.
        est_tokens = (len(system) + len(prompt)) // 3
        if est_tokens + num_predict > num_ctx:
            num_ctx = profile.num_ctx
        # PR #40 (C3): bugetul de context verificat la fiecare apel —
        # tokeni per secțiune, plafoane, num_ctx verificat tare, ca
        # Ollama să nu taie promptul în tăcere.
        # PR #41: bugetul se taie determinist, nu doar avertizează.
        # System-ul se reduce la plafon; promptul își păstrează sarcina
        # exactă întreagă la final (coada), tăierea lovește mijlocul
        # (context/exemplu), iar avertismentul numește sacrificiul.
        # Promptul întreg poartă context + codul curent, deci plafonul lui
        # efectiv e fereastra rămasă (num_ctx - ieșire - system), nu
        # plafonul sarcinii exacte; coada (sarcina + instrucțiunea finală)
        # rămâne întreagă, mijlocul se taie.
        prompt_cap = max(1500, num_ctx - num_predict - 2500)
        trimmed = trim_context_sections(
            {"system": system, "task": prompt},
            caps={"system": 2500, "task": prompt_cap}, preserve=("task",))
        if trimmed["sacrificed"]:
            system = trimmed["sections"]["system"]
            prompt = trimmed["sections"]["task"]
            if self.on_log is not None:
                self.on_log(
                    "✂ Buget context: secțiunea "
                    + ", ".join(trimmed["sacrificed"])
                    + " tăiată pe blocuri întregi — regulile obligatorii "
                      "(SEARCH exact, cereri, ritm, ALREADY_IMPLEMENTED) "
                      "păstrate întregi.")
            if trimmed.get("overflow") and self.on_log is not None:
                # PR #52: o singura data per rulare, cu numerele.
                warn_key = tuple(trimmed["overflow"])
                if getattr(self, "_overflow_warned", None) != warn_key:
                    self._overflow_warned = warn_key
                    sizes = ", ".join(
                        f"{n} {trimmed['per_section'].get(n, '?')} tokeni"
                        for n in trimmed["overflow"])
                    self.on_log(
                        "⚠ Buget context: blocurile obligatorii singure "
                        f"depășesc plafonul ({sizes} peste 2500) — le "
                        "păstrez întregi (muncitorul fără ele răspunde "
                        "gol). Avertismentul nu se repetă la fiecare apel.")
        audit = context_budget_audit(
            {"system": system, "task": prompt}, num_ctx, num_predict)
        self.last_context_audit = audit
        for warning in audit["warnings"]:
            # Avertismentul de secțiune peste plafon nu se mai repetă la
            # fiecare apel după tăiere; rămâne doar cel de num_ctx.
            if "num_ctx" in warning and self.on_log is not None:
                self.on_log(warning)
        url = f"{self.base_url}/api/generate"

        def _think_value(effort: Optional[str], think_on: bool):
            """Valoarea parametrului think pentru un apel (None = nu trimite)."""
            if profile.think is None:
                return None
            if not think_on:
                # gpt-oss în Ollama acceptă doar low/medium/high;
                # false e ignorat (verificarea în trei, Claude) —
                # „gândire oprită" înseamnă efort low real.
                return "low" if profile.family == "gpt-oss" else False
            if profile.family == "gpt-oss" and effort:
                # gpt-oss acceptă efortul ca string în parametrul think.
                return effort
            return True

        prompt_holder = {"prompt": prompt}

        def _generate_once(effort: Optional[str], think_on: bool, predict: int) -> str:
            _check_cancel(cancel)
            self.last_truncated = False
            self.last_looped = False
            self.last_parse_error = None
            self.last_empty = False
            self.last_done_reason = ""
            self.last_eval_count = None
            self.last_prompt_eval_count = None
            self._loop_checked_at = 0
            system_text = system
            if think_on and effort:
                system_text = f"{system}\nReasoning: {effort}"
            options: dict[str, Any] = {
                "num_ctx": num_ctx,
                "num_predict": predict,
                "temperature": temperature,
                "top_p": 0.9,
                "top_k": 40,
                "repeat_penalty": CODE_REPEAT_PENALTY,  # PR #40: neutru la cod
                "repeat_last_n": 256,
            }
            if self.num_thread > 0:
                options["num_thread"] = self.num_thread
            payload = {
                "model": used_model,
                "system": system_text,
                "prompt": prompt_holder["prompt"],
                "stream": True,
                "keep_alive": QWEN_KEEP_ALIVE,
                "options": options,
            }
            think_value = _think_value(effort, think_on)
            if think_value is not None:
                payload["think"] = think_value

            def _post(body: dict):
                return run_cancellable(
                    lambda: requests.post(url, json=body, stream=True, timeout=(10, 600)), cancel)

            try:
                response = _post(payload)
                if response.status_code != 200 and "think" in payload:
                    body = response.text[:300]
                    response.close()
                    if "think" in body.lower():
                        # Modelul/Ollama refuză parametrul think: reîncercăm o
                        # dată fără el, ca orice model să poată lucra în fabrică.
                        if self.on_log is not None:
                            self.on_log(
                                f"⚠ Ollama a refuzat parametrul think pentru {used_model}; "
                                "reîncerc fără el.")
                        payload = {k: v for k, v in payload.items() if k != "think"}
                        response = _post(payload)
            except Cancelled:
                raise
            except requests.RequestException as exc:
                raise AgentError(f"Nu mă pot conecta la Ollama ({url}): {exc}") from exc
            if response.status_code != 200:
                body = response.text[:300]
                classified = classify_tool_call_parse_error(
                    response.text[:8000])
                response.close()
                if classified is not None:
                    # PR #53: eroarea de parsare nu arde încercarea.
                    self.last_parse_error = classified
                    if classified["text"]:
                        if self.on_log is not None:
                            self.on_log(
                                "↩ Eroare de parsare Ollama (tool call) "
                                "recuperată: "
                                + (f"cerere servită ({', '.join(parse_need_files(classified['text']))})"
                                   if classified["kind"] == "need"
                                   else "blocuri SEARCH/REPLACE recuperate")
                                + " fără arderea încercării.")
                        return classified["text"]
                    return ""
                raise AgentError(f"Ollama a răspuns cu HTTP {response.status_code}: {body}")

            finished = threading.Event()

            def watchdog() -> None:
                # Închide conexiunea imediat ce se apasă Stop, ca să nu așteptăm următorul token.
                while not finished.is_set():
                    if cancel is not None and cancel.wait(0.2):
                        try:
                            response.close()
                        except Exception:  # noqa: BLE001
                            pass
                        return

            if cancel is not None:
                threading.Thread(target=watchdog, daemon=True).start()

            chunks: list[str] = []
            thinking_chunks: list[str] = []
            try:
                for raw in response.iter_lines():
                    _check_cancel(cancel)
                    if not raw:
                        continue
                    try:
                        data = json.loads(raw)
                    except ValueError:
                        continue
                    if "error" in data:
                        classified = classify_tool_call_parse_error(
                            str(data["error"]))
                        if classified is not None:
                            # PR #53: cerere/blocuri recuperate curg prin
                            # mașinăria obișnuită; gândirea fără cod se
                            # reia proaspăt în generate(). Niciuna nu
                            # arde încercarea (main.py, 2026-12-26).
                            self.last_parse_error = classified
                            if classified["text"]:
                                if self.on_log is not None:
                                    self.on_log(
                                        "↩ Eroare de parsare Ollama "
                                        "(tool call) recuperată: "
                                        + (f"cerere servită ({', '.join(parse_need_files(classified['text']))})"
                                           if classified["kind"] == "need"
                                           else "blocuri SEARCH/REPLACE "
                                                "recuperate")
                                        + " fără arderea încercării.")
                                chunks.append(classified["text"])
                                if on_token is not None:
                                    on_token(classified["text"])
                            break
                        raise AgentError(f"Ollama: {data['error']}")
                    # PR #34: gândirea internă vine în câmpul separat
                    # `thinking` (Ollama, la modelele cu gândire pornită).
                    # O captăm pentru distilarea planului; codul rămâne doar
                    # din `response`, ca până acum. Fără câmp, nimic nu se
                    # schimbă.
                    thought = strip_harmony_markers(str(data.get("thinking", "")))
                    if thought:
                        thinking_chunks.append(thought)
                    piece = strip_harmony_markers(str(data.get("response", "")))
                    if piece:
                        chunks.append(piece)
                        if on_token is not None:
                            on_token(piece)
                    # PR #52: frâna de repetare verifică gândirea +
                    # răspunsul pe parcurs (cazul main.py, 2026-12-26:
                    # sute de NEED_FILE identice cu marcaje Harmony în
                    # gândire, bugetul ars pe repetare). Oprim apelul
                    # devreme; reîncercarea proaspătă e în generate().
                    streamed = sum(len(c) for c in thinking_chunks) + \
                        sum(len(c) for c in chunks)
                    if streamed - getattr(self, "_loop_checked_at", 0) >= 500:
                        self._loop_checked_at = streamed
                        tail = ("".join(thinking_chunks)[-12000:]
                                + "".join(chunks)[-12000:])
                        if detect_repetition(tail):
                            self.last_looped = True
                            if self.on_log is not None:
                                self.on_log(
                                    "⚠ Buclă repetitivă oprită: muncitorul "
                                    "repetă aceeași cerere/fragment fără "
                                    "cod — opresc apelul devreme, fără "
                                    "arderea întregului buget.")
                            break
                    if data.get("done"):
                        self.last_done_reason = str(data.get("done_reason") or "")
                        self.last_eval_count = data.get("eval_count")
                        self.last_prompt_eval_count = data.get("prompt_eval_count")
                        self.last_truncated = data.get("done_reason") == "length"
                        break
            except (Cancelled, AgentError):
                raise
            except Exception as exc:  # noqa: BLE001
                if cancel is not None and cancel.is_set():
                    raise Cancelled() from exc
                raise AgentError(f"Conexiunea cu Ollama s-a întrerupt: {exc}") from exc
            finally:
                finished.set()
                try:
                    response.close()
                except Exception:  # noqa: BLE001
                    pass
            _check_cancel(cancel)
            if thinking_chunks:
                self._thinking_parts.append("".join(thinking_chunks))
            text = strip_harmony_markers("".join(chunks))
            if self.last_looped:
                # Din buclă rămâne o singură cerere unică, servită o dată.
                collapsed = collapse_looped_requests(
                    text + "\n" + "".join(thinking_chunks))
                if collapsed.strip():
                    return collapsed
            return text

        def _log(message: str) -> None:
            if self.on_log is not None:
                self.on_log(message)

        def _grown_budget(predict: int) -> int:
            """Buget mărit ×1,5, plafonat la ce încape în context (prompt + ieșire ≤ num_ctx)."""
            room = num_ctx - est_tokens
            if room <= predict:
                return predict
            return min(int(predict * 1.5), room)

        think_on = profile.think is True
        effort = profile.reasoning_effort if think_on else None
        self._thinking_parts = []
        text = _generate_once(effort, think_on, num_predict)

        # PR #52/#53: bucla repetitivă și eroarea de parsare tool-call
        # (gândire fără cod) se reiau proaspăt, cu efort coborât o
        # treaptă, fără arderea încercării, cu plafon mic comun.
        fresh_retries = 0
        while (self.last_looped or getattr(self, "last_parse_error", None)) \
                and fresh_retries < 2:
            parse_error = getattr(self, "last_parse_error", None)
            if parse_error and parse_error.get("text"):
                break  # cerere/blocuri recuperate: răspuns valid
            fresh_retries += 1
            lowered = lower_effort(effort) if think_on else None
            if lowered is not None:
                effort = lowered
            if parse_error:
                # Instrucțiune scurtă, în engleză (limba muncitorului);
                # excerptul exact e deja în prompt — regula simbolului
                # curent oprește înlocuirea întregului fișier din excerpt.
                note = ("\n\nYour last reply was planning text, not code, "
                        "and could not be parsed. Write only SEARCH/REPLACE "
                        "blocks now, no planning. Replace ONLY the body of "
                        "the current symbol named in the task, never the "
                        "whole file; copy SEARCH text only from the exact "
                        "excerpt above.")
                if note not in prompt_holder["prompt"]:
                    prompt_holder["prompt"] += note
                _log("⚠ Eroare de parsare Ollama (tool call) recuperată: "
                     "gândire fără cod — reîncerc proaspăt"
                     f"{f' cu efort de gândire {effort}' if think_on and effort else ''} "
                     "fără arderea încercării.")
            else:
                _log(f"⚠ Buclă repetitivă: reîncerc proaspăt"
                     f"{f' cu efort de gândire {effort}' if think_on and effort else ''} "
                     "(fără arderea încercării).")
            text = _generate_once(effort, think_on, num_predict)
        if getattr(self, "last_parse_error", None) \
                and not self.last_parse_error.get("text"):
            raise AgentError(
                "Ollama: eroare de parsare tool call repetată și după "
                "reluările proaspete (gândire fără cod).")

        def _budget_failed(current: str) -> bool:
            # Răspunsul gol e tot eșec de buget: gândirea poate consuma tot
            # bugetul fără să apuce să scrie cod, iar Ollama poate închide
            # cu done_reason „stop" și text gol — scara trebuie să-l prindă
            # la fel ca trunchierea, nu să ardă o încercare din 5.
            return self.last_truncated or not current.strip()

        def _failure_label() -> str:
            return "Trunchiere" if self.last_truncated else "Răspuns gol"

        if _budget_failed(text) and not self.last_looped:
            # Trepte de efort: coborâm gândirea treaptă cu treaptă (maxim 2
            # reîncercări), ca mai mult buget să rămână pentru cod.
            retries = 0
            while think_on and lower_effort(effort) is not None and retries < 2:
                effort = lower_effort(effort)
                retries += 1
                _log(f"⚠ {_failure_label()}: reîncerc cu efort de gândire {effort} "
                     "(fără arderea încercării).")
                text = _generate_once(effort, True, num_predict)
                if not _budget_failed(text) or self.last_looped:
                    break
            if _budget_failed(text) and not self.last_looped:
                # Treapta finală: gândire oprită (dacă era pornită) + buget mărit.
                bigger = _grown_budget(num_predict)
                if think_on:
                    _log(f"⚠ {_failure_label()}: reîncerc cu gândire minimă "
                         f"({'efort low — modelul nu oprește gândirea' if profile.family == 'gpt-oss' else 'oprită'}) și buget "
                         f"mărit la {bigger} tokeni (fără arderea încercării).")
                    text = _generate_once(None, False, bigger)
                elif bigger > num_predict:
                    _log(f"⚠ {_failure_label()}: reîncerc cu buget mărit la {bigger} "
                         "tokeni (fără arderea încercării).")
                    text = _generate_once(None, False, bigger)
                else:
                    _log(f"⚠ {_failure_label()}: bugetul nu poate crește în contextul "
                         "curent (prompt + ieșire ar depăși fereastra).")
        self.last_empty = not text.strip()
        self.last_thinking = "\n".join(self._thinking_parts)
        if self.last_empty:
            # Răspunsul gol clasificat după cauză (PR #43): eroare de
            # infrastructură numită, nu „gol" generic repetat identic.
            self.last_empty_kind = classify_empty_response(
                text, getattr(self, "last_done_reason", ""),
                getattr(self, "last_eval_count", None), self.last_thinking)
            _log(f"⚠ Răspuns gol clasificat: "
                 f"{EMPTY_KIND_RO.get(self.last_empty_kind, self.last_empty_kind)} "
                 f"(done_reason={getattr(self, 'last_done_reason', '') or '?'}, "
                 f"eval_count={getattr(self, 'last_eval_count', None)}, "
                 f"prompt_eval_count={getattr(self, 'last_prompt_eval_count', None)}).")
        else:
            self.last_empty_kind = ""
        return text

    # ----- memoria gândirii distilate (PR #34) ---------------------------- #
    def _load_plan(self, rel: str) -> dict:
        plan = None
        loader = getattr(self, "plan_load", None)
        if loader is not None:
            try:
                plan = loader(rel)
            except Exception:  # noqa: BLE001 — planul e optimizare, nu oprește fabrica
                plan = None
        if not isinstance(plan, dict):
            plan = (getattr(self, "_plans_memory", None) or {}).get(rel) or {}
        return dict(plan) if isinstance(plan, dict) else {}

    def _save_plan(self, rel: str, plan: dict) -> None:
        memory = getattr(self, "_plans_memory", None)
        if memory is None:
            memory = self._plans_memory = {}
        memory[rel] = plan
        saver = getattr(self, "plan_save", None)
        if saver is not None:
            try:
                saver(rel, plan)
            except Exception:  # noqa: BLE001
                pass

    def _plan_prompt_text(self, rel: str, focus_text: str = "",
                          feedback: str = "") -> str:
        """Textul planului salvat pentru prompt, cu igiena contradicțiilor."""
        plan = self._load_plan(rel)
        contradicted = plan_contradicted_identifiers(feedback)
        if contradicted:
            plan = merge_thinking_plan(plan, [], contradicted=contradicted, rel=rel)
            self._save_plan(rel, plan)
        return render_thinking_plan(plan, focus_text=focus_text)

    def _capture_thinking_plan(self, rel: str, attempt: int = 1,
                               on_log: Optional[Callable[[str], None]] = None) -> None:
        """Distilează gândirea ultimului apel în planul fișierului și o salvează."""
        decisions = distill_thinking_plan(getattr(self, "last_thinking", ""))
        if not decisions:
            return
        plan = merge_thinking_plan(self._load_plan(rel), decisions,
                                   source="thinking", attempt=attempt, rel=rel)
        self._save_plan(rel, plan)
        active = sum(1 for e in plan.get("decisions", []) if e.get("status") == "active")
        log = on_log or self.on_log
        if log is not None:
            log(f"🧠 Plan de gândire salvat pentru {rel} ({active} decizii).")

    def _satisfy_need_files(self, requested_files: list[str], rel: str,
                            project_files: Optional[list[str]], project_type: str,
                            ctx: dict[str, str], provided: set[str],
                            unavailable: set[str],
                            on_need_file: Callable[[str], Optional[str]],
                            ) -> tuple[dict[str, str], bool, list[str], list[str]]:
        """Satisface cererile NEED_FILE dintr-un răspuns al modelului.

        Întoarce (ctx, added, repeated, failed):
        - added: s-a adăugat cel puțin un fișier nou în context;
        - repeated: cereri canonice deja furnizate în această încercare
          (cheie: cale rezolvată + simbol) — pentru ele NU se mai cheamă
          `on_need_file`, modelul primește nota fermă „already received";
        - failed: cereri nesatisfăcute (indisponibile sau fișierul curent).
        """
        added = False
        repeated: list[str] = []
        failed: list[str] = []
        index_paths = [path for _, path, _ in build_file_index(project_files or [], project_type)]
        for req in requested_files[:6]:
            # Canonicalizăm cererea (cifră/cale-placeholder → cale reală), ca
            # același fișier cerut în două forme să nu intre de două ori în context.
            resolved = resolve_need_request(req, index_paths)
            canonical = req
            if resolved is not None:
                canonical = f"{resolved[0]}:{resolved[1]}" if resolved[1] else resolved[0]
            if canonical in provided or canonical in ctx:
                if canonical not in repeated:
                    repeated.append(canonical)
                continue
            if canonical == rel or canonical in unavailable:
                failed.append(req)
                continue
            extra = on_need_file(canonical)
            if extra is not None:
                ctx = {canonical: extra, **ctx}
                provided.add(canonical)
                added = True
            else:
                unavailable.add(canonical)
                failed.append(req)
        return ctx, added, repeated, failed

    def _rhythm_gate(self, rhythm: RequestRhythm, served: int,
                     on_log: Optional[Callable[[str], None]]) -> bool:
        """Ritmul cerere–cod, impus mecanic (PR #41, precizarea lui Liviu).

        Cere o funcție, scrie cod, cere alta — în timpul scrisului, ca
        să fie mai atent. După plafonul de runde fără cod, cererile se
        închid până la primul cod/patch; refuzul e scurt, în engleză.
        """
        if rhythm.ask(served):
            return True
        log = on_log or self.on_log
        if log is not None:
            log(f"📚 Ritm cereri frânat: {rhythm.rounds_without_code} "
                "runde de cereri fără cod între ele — cererile se "
                "închid până la primul cod/patch.")
        if rhythm.refusals >= 3:
            raise AgentError(
                "Modelul cere încontinuu fără să scrie cod "
                "(ritmul cerere–cod refuzat de 3 ori).")
        return False

    def _handle_need_file_burst(
            self, raw: str, rel: str, project_files: Optional[list[str]],
            project_type: str, ctx: dict[str, str], provided: set[str],
            unavailable: set[str],
            on_need_file: Callable[[str], Optional[str]],
            on_need_func: Optional[Callable[[str], Optional[str]]],
            on_log: Optional[Callable[[str], None]],
            write_now: str) -> tuple[dict[str, str], str]:
        """Rafala NEED_FILE, frânată și redirecționată (PR #41, precizare).

        Aceleași duplicate tăiate și plafoane ca NEED_FUNC/NEED_FACT,
        numărate împreună prin `provided`. NEED_FILE pentru un simbol
        (funcție, câmp binding, clasă) nu se servește ca fișier: dacă
        simbolul are fișă în hartă, bibliotecarul o aduce (NEED_FUNC);
        dacă nu, modelul află o singură dată, în engleză, că nu e
        fișier și scrie codul. Întoarce (ctx, nota_de_feedback).
        """
        values = [v for kind, v in parse_need_requests_typed(raw)
                  if kind == "NEED_FILE"]
        braked = brake_requests(values, provided)
        log = on_log or self.on_log
        if log is not None and (braked["duplicates"] or braked["over_cap"]):
            log(f"📚 Frână cereri: {braked['duplicates']} duplicate "
                f"tăiate, {len(braked['serve'])} cereri servite"
                + (f", {len(braked['over_cap'])} peste plafon"
                   if braked["over_cap"] else "") + ".")
        index_paths = [p for _, p, _ in build_file_index(
            project_files or [], project_type)]
        file_requests: list[str] = []
        notes: list[str] = []
        for req in braked["serve"]:
            info = classify_need_file_request(req, index_paths)
            if info["kind"] in ("file", "unknown"):
                # Fișier adevărat sau cale necunoscută: servirea de
                # fișiere decide (conținut sau nota „unavailable").
                file_requests.append(req)
                continue
            provided.add(req)  # spus o dată, nu se mai repetă
            symbol = info["symbol"] or req
            leaf = symbol.rsplit(".", 1)[-1]
            answer = on_need_func(leaf) if on_need_func else None
            if answer:
                notes.append(
                    f"`{symbol}` is not a file; here is its function "
                    f"card instead (ask with NEED_FUNC next time):\n{answer}")
            else:
                notes.append(
                    f"`{symbol}` is not a file and has no card in the "
                    "map. Do not request it again — "
                    f"{write_now} with the compact map and signatures "
                    "you already received.")
        repeated: list[str] = []
        failed: list[str] = []
        if file_requests:
            ctx, _added, repeated, failed = self._satisfy_need_files(
                file_requests, rel, project_files, project_type,
                ctx, provided, unavailable, on_need_file)
        if repeated or failed:
            notes.append(self._need_file_note(repeated, failed, write_now))
        if braked["over_cap"]:
            notes.append(
                "Request limit reached for this task. Write the code "
                "now with what you already received.")
        return ctx, "\n\n".join(n for n in notes if n.strip())

    @staticmethod
    def _need_file_note(repeated: list[str], failed: list[str], write_now: str) -> str:
        """Nota de feedback după o rundă NEED_FILE fără fișiere noi adăugate."""
        parts = [
            f"You already received `{canonical}` above. Do not request it again — {write_now}."
            for canonical in repeated
        ]
        if failed:
            parts.append(
                f"Requested files ({', '.join(failed)}) are unavailable. "
                f"Request files BY THEIR NUMBER from the project file index (e.g. NEED_FILE: 3), or {write_now}."
            )
        return "\n".join(parts)

    def write_file(self, rel: str, description: str, requirements: str, project_type: str,
                   project_files: Optional[list[str]] = None,
                   context: Optional[dict[str, str]] = None,
                   project_map: Optional[str] = None,
                   on_need_file: Optional[Callable[[str], Optional[str]]] = None,
                   on_ask_gemini: Optional[Callable[[str], str]] = None,
                   on_need_func: Optional[Callable[[str], Optional[str]]] = None,
                   previous_code: Optional[str] = None,
                   feedback: Optional[str] = None,
                   on_token: Optional[Callable[[str], None]] = None,
                   cancel: Optional[threading.Event] = None,
                   contract: Optional[dict] = None,
                   attempt: int = 1,
                   force_full: bool = False,
                   on_log: Optional[Callable[[str], None]] = None) -> str:
        """Generează conținutul unui fișier, cu suport pentru NEED_FILE multiplu și ASK_GEMINI.

        Cu force_full=True, modul patch e dezactivat: modelul rescrie fișierul
        complet (plafon mare de tokeni) chiar dacă există o versiune anterioară —
        folosit după eșecuri repetate de patch (bucle/trunchieri)."""
        ctx = dict(context or {})
        unavailable: set[str] = set()
        # PR #45: contextul inițial NU numără în plafonul de cereri —
        # cu ≥12 intrări de context, toate cererile noi cădeau peste
        # plafon din prima rundă. `provided` = doar cereri servite.
        provided: set[str] = set()
        current_feedback = feedback or ""
        raw = ""
        file_asks = 0
        gemini_asks = 0
        # PR #34: planul de gândire salvat pornește încercarea de la deciziile
        # deja luate; contradicțiile din feedback se marchează respinse întâi.
        plan_text = self._plan_prompt_text(
            rel, focus_text=f"{requirements}\n{current_feedback}", feedback=current_feedback)
        easy_help = ""
        loader = getattr(self, "easy_help_load", None)
        if loader is not None:
            try:
                easy_help = loader(rel, requirements, previous_code) or ""
            except Exception:
                easy_help = ""
        if plan_text:
            log = on_log or self.on_log
            if log is not None:
                n = plan_text.count("\n- ") + (1 if plan_text.startswith("- ") else 0)
                log(f"🧠 Refolosesc planul de gândire salvat pentru {rel} ({n} decizii).")

        # PR #37: cererile la bibliotecar (NEED_FUNC) sunt gratuite și nu
        # ard încercări — muncitorul cere o funcție, scrie cod, cere alta.
        # Bucla are plafon de siguranță, nu de zgârcenie: timpul nu contează.
        # PR #41 (precizarea lui Liviu): ritmul e impus mecanic — cererile
        # se fac în timpul scrisului, nu în rafală înainte.
        # PR #45: ritmul e per fișier, nu per apel — cerere → cod →
        # cerere se ține minte între încercările aceluiași fișier.
        rhythms = getattr(self, "_rhythms_by_file", None)
        if rhythms is None:
            rhythms = self._rhythms_by_file = {}
        rhythm = rhythms.setdefault(rel, RequestRhythm())
        for _ in range(24):  # NEED_FILE + ASK_GEMINI + NEED_FUNC + generarea finală
            allow_need = (on_need_file is not None) and (file_asks < 4)
            allow_ask = (on_ask_gemini is not None) and (gemini_asks < 2)

            system, prompt = self.build_prompt(
                rel, description, requirements, project_type,
                project_files, ctx, project_map, previous_code,
                current_feedback or None,
                allow_need_file=allow_need,
                allow_ask_gemini=allow_ask,
                force_full=force_full,
                contract=contract,
                thinking_plan=plan_text or None,
                easy_help=easy_help or None,
            )
            is_patch = use_patch_mode(previous_code) and not force_full
            model = self._pick_model(
                is_patch=is_patch, attempt=attempt,
                estimated_lines=_estimated_lines(contract, previous_code),
                has_dependencies=bool(ctx),
            )
            raw = self.generate(system, prompt, on_token, cancel,
                                model=model, **self._mode_kwargs(is_patch, model=model))

            # 0) Refuzul modelului nu e o eroare de generare: aceeași sarcină
            # ar primi același refuz, deci nu ardem încercări — escaladăm.
            refusal = refusal_problem(raw)
            if refusal:
                raise ModelRefusalError(f"{self._label(model)}: {refusal}")

            # 1) Verifică dacă modelul local cere fișiere. PR #41
            # (precizare): rafala NEED_FILE se frânează la fel ca
            # NEED_FUNC, iar simbolurile deghizate în fișiere
            # (binding.*, funcții, clase) se redirecționează la fișă.
            requested_files = parse_need_files(raw)
            if requested_files:
                if allow_need and not self._rhythm_gate(
                        rhythm, len(requested_files), on_log):
                    current_feedback = (
                        current_feedback + "\n" + RHYTHM_REFUSAL).strip()
                    continue
                if allow_need:
                    file_asks += 1
                    ctx, note = self._handle_need_file_burst(
                        raw, rel, project_files, project_type, ctx,
                        provided, unavailable, on_need_file, on_need_func,
                        on_log, "write the code now")
                    if note:
                        current_feedback = (
                            current_feedback + "\n\n" + note).strip()
                    continue
                note = self._need_file_note(
                    [], list(requested_files), "write the code now")
                current_feedback = (current_feedback + "\n" + note).strip()
                continue

            # 1b) Verifică dacă modelul cere o fișă bibliotecarului (PR #37).
            # PR #41: frâna pe rafala de cereri — duplicatele se taie,
            # distinctele per sarcină și totalul per apel au plafon;
            # peste plafon muncitorul scrie cod cu ce are deja.
            func_requests = parse_need_func(raw)
            if func_requests:
                if not self._rhythm_gate(rhythm, len(func_requests), on_log):
                    current_feedback = (
                        current_feedback + "\n" + RHYTHM_REFUSAL).strip()
                    continue
                raw_requests = [r for r in parse_need_requests_raw(raw)]
                braked = brake_requests(raw_requests, provided)
                log = on_log or self.on_log
                if log is not None and (braked["duplicates"] or braked["over_cap"]):
                    log(f"📚 Frână cereri: {braked['duplicates']} duplicate "
                        f"tăiate, {len(braked['serve'])} cereri servite"
                        + (f", {len(braked['over_cap'])} peste plafon"
                           if braked["over_cap"] else "") + ".")
                answers: list[str] = []
                for request in braked["serve"]:
                    answer = on_need_func(request) if on_need_func else None
                    provided.add(request)
                    if answer:
                        answers.append(answer)
                if answers:
                    current_feedback = (
                        current_feedback + "\n\nThe librarian brought:\n"
                        + "\n\n".join(answers)
                        + "\nContinue writing the code; ask for another "
                          "function only if you truly need it."
                    ).strip()
                elif braked["over_cap"]:
                    current_feedback = (
                        current_feedback
                        + "\nRequest limit reached for this task. Write the "
                          "code now with what you already received."
                    ).strip()
                else:
                    current_feedback = (
                        current_feedback
                        + "\nThe library has no card for that. Write the code "
                          "with the compact map and signatures you received, "
                          "or ask for a different function."
                    ).strip()
                continue

            # 1c) PR #40 (G12): cere fără rușine fapte externe (NEED_FACT).
            # Fabrica răspunde din fișele de fapte verificate; dacă lipsește
            # fișa, cererea urcă la Gemini prin ASK_GEMINI, nu se ghicește.
            fact_requests = parse_need_fact(raw)
            if fact_requests:
                if not self._rhythm_gate(rhythm, len(fact_requests), on_log):
                    current_feedback = (
                        current_feedback + "\n" + RHYTHM_REFUSAL).strip()
                    continue
                braked = brake_requests(parse_need_requests_raw(raw), provided)
                log = on_log or self.on_log
                if log is not None and (braked["duplicates"] or braked["over_cap"]):
                    log(f"📚 Frână cereri: {braked['duplicates']} duplicate "
                        f"tăiate, {len(braked['serve'])} cereri servite.")
                answers = []
                for request in braked["serve"]:
                    facts = external_api_facts_for(rel, request, requirements)
                    provided.add(request)
                    if facts:
                        answers.append(facts)
                if answers:
                    current_feedback = (
                        current_feedback + "\n\nVerified external facts:\n"
                        + "\n\n".join(answers)
                        + "\nContinue writing the code now.").strip()
                elif allow_ask and on_ask_gemini is not None:
                    gemini_asks += 1
                    hint = on_ask_gemini(
                        "External library fact needed: " + "; ".join(fact_requests))
                    current_feedback = (
                        current_feedback + f"\n\nGemini clarification:\n{hint}").strip()
                else:
                    current_feedback = (
                        current_feedback
                        + "\nNo verified fact sheet for that library. Use "
                          "only APIs you are sure of and keep the call simple.").strip()
                continue

            # 1d) PR #40: testele proprii ale muncitorului se anunță în
            # jurnal (Liviu: „dacă vrea își face singur teste, doar să mă
            # anunțe") — nu sunt poartă, nu blochează nimic.
            for own_test in parse_own_tests(raw):
                log = on_log or self.on_log
                if log is not None:
                    log(f"🎓 Muncitorul și-a făcut un test propriu: {own_test}")

            # 2) Verifică dacă modelul local pune o întrebare lui Gemini
            question = parse_ask_gemini(raw)
            if question:
                if allow_ask:
                    gemini_asks += 1
                    hint = on_ask_gemini(question)
                    if hint:
                        current_feedback = (current_feedback + f"\n\nGemini clarification:\n{hint}").strip()
                        continue
                current_feedback = (current_feedback + "\nDo NOT ask more questions; output the code now.").strip()
                continue

            # 3) A generat cod. PR #41 (precizare): rafala de cereri
            # lipită DUPĂ cod (jurnalul 2026-12-23 14:18: patch-uri +
            # fișier + zeci de NEED_FILE) nu se servește și nu poluează
            # codul; frâna o numără în jurnal, candidatul rămâne.
            trailing = parse_need_requests_typed(raw)
            if len(trailing) >= 2:
                braked = brake_requests(
                    [v for _k, v in trailing], provided)
                log = on_log or self.on_log
                if log is not None and braked["duplicates"]:
                    log(f"📚 Frână cereri: {braked['duplicates']} "
                        "duplicate tăiate, 0 cereri servite "
                        "(rafală după cod, ignorată).")
            served_before_code = rhythm.wrote_code()
            if served_before_code:
                log = on_log or self.on_log
                if log is not None:
                    log(f"📚 Ritm respectat: cerere → cod "
                        f"({served_before_code} cereri servite înainte "
                        "de cod).")
            break

        # PR #34: gândirea apelului se distilează în plan chiar și când
        # încercarea eșuează — deciziile bune nu se pierd cu eșecul.
        self._capture_thinking_plan(rel, attempt=attempt, on_log=on_log)
        if parse_need_files(raw) or parse_ask_gemini(raw) or parse_need_func(raw):
            raise AgentError(f"{self._label(model)} nu a generat cod după clarificări.")
        if self.last_looped:
            raise AgentError(f"{self._label(model)} a intrat în buclă repetitivă în timpul generării.")
        if self.last_truncated:
            raise AgentError(f"Răspunsul {self._label(model)} a fost trunchiat (limită num_predict atinsă).")

        # PR #44: ALREADY_IMPLEMENTED cu dovezi, fără cod nou = codul
        # curent rămâne; grupul verifică liniile-dovadă în cod.
        self.last_already_implemented = parse_already_implemented(raw)
        if (self.last_already_implemented and previous_code
                and "<<<<<<< SEARCH" not in raw and "```" not in raw):
            log = on_log or self.on_log
            if log is not None:
                log(f"✔ {rel}: muncitorul declară cerințe deja "
                    "implementate, cu linii-dovadă — verific dovezile, "
                    "nu cer schimbarea codului bun.")
            return previous_code
        # PR #40 (C4+G1): editare pe simbol — modelul a scris doar corpul
        # funcției, fabrica îmbină determinist. Patch-ul SEARCH rămâne
        # rezervă unde editarea pe simbol nu se aplică.
        symbol_body = parse_symbol_body(raw) if previous_code else None
        if symbol_body is not None:
            spliced = apply_symbol_body(previous_code, rel,
                                        symbol_body[0], symbol_body[1])
            if spliced is not None:
                if on_log:
                    on_log(f"🧩 {rel}: corpul lui {symbol_body[0]} îmbinat "
                           "determinist (semnătura și importurile păstrate).")
                self._capture_thinking_plan(rel, attempt=attempt, on_log=on_log)
                return spliced
        if use_patch_mode(previous_code) and not force_full:
            code = None
            patch_exc: Optional[PatchError] = None
            try:
                code = apply_patches(previous_code, raw, rel=rel)
            except PatchMismatchError as exc:
                # PR #33: SEARCH-ul ghicit nu arde încercarea pe orb. O singură
                # reîncercare cu excerptul exact al zonei vizate; abia eșecul
                # ei contează ca încercare eșuată (rescrierea completă de rezervă).
                if on_log:
                    on_log("⚠ Patch-ul nu se potrivește cu fișierul curent — "
                           "reîncerc cu excerptul exact al zonei.")
                zone = _excerpt_for_failed_search(rel, previous_code, exc.search_block, 6000)
                note = f"{current_feedback}\n{_mismatch_retry_note(exc)}".strip()
                system, prompt = self.build_prompt(
                    rel, description, requirements, project_type, project_files, ctx, project_map,
                    previous_code, note, allow_need_file=False, allow_ask_gemini=False,
                    contract=contract, extra_excerpt=zone, thinking_plan=plan_text or None)
                retry_raw = self.generate(system, prompt, on_token, cancel,
                                          model=model, **self._mode_kwargs(True, model=model))
                refusal = refusal_problem(retry_raw)
                if refusal:
                    raise ModelRefusalError(f"{self._label(model)}: {refusal}")
                if self.last_looped or self.last_truncated or self.last_empty:
                    patch_exc = exc
                else:
                    try:
                        code = apply_patches(previous_code, retry_raw, rel=rel)
                    except PatchError as retry_exc:
                        patch_exc = retry_exc
            except PatchError as exc:
                patch_exc = exc
            if code is None:
                exc = patch_exc
                note = (
                    f"{current_feedback}\n"
                    f"The SEARCH/REPLACE attempt failed ({exc}). Return the complete file instead."
                ).strip()
                system, prompt = self.build_prompt(
                    rel, description, requirements, project_type, project_files, ctx, project_map,
                    previous_code, note, allow_need_file=False, allow_ask_gemini=False, force_full=True,
                    contract=contract, thinking_plan=plan_text or None)
                # Rescrierea completă de rezervă rămâne mereu pe modelul principal.
                fallback_raw = self.generate(system, prompt, on_token, cancel,
                                             model=self.model, **self._mode_kwargs(False))
                refusal = refusal_problem(fallback_raw)
                if refusal:
                    raise ModelRefusalError(f"{self._label(self.model)}: {refusal}")
                if self.last_looped or self.last_truncated:
                    raise AgentError("Generarea completă de rezervă a fost trunchiată sau a intrat în buclă.")
                if self.last_empty:
                    raise AgentError(f"{self._label(self.model)} a returnat un răspuns gol la generarea completă de rezervă (după scara anti-trunchiere).")
                code = extract_code(fallback_raw, rel=rel)
        else:
            code = extract_code(raw, rel=rel)
        if not code.strip():
            kind = classify_empty_response(raw)
            raise AgentError(
                f"{self._label(model)} a returnat un răspuns gol "
                f"({EMPTY_KIND_RO.get(kind, kind)}).")
        self.last_already_implemented = parse_already_implemented(raw)
        if previous_code and sanitize_code_output(code, rel) == sanitize_code_output(previous_code, rel):
            if self.last_already_implemented:
                # PR #44: cod identic corect + dovezi = cerință deja
                # bună, nu eșec. Verificarea dovezilor e în grup.
                return previous_code
            raise IdenticalCodeError(
                f"{self._label(model)} a produs cod identic cu versiunea anterioară pentru `{rel}`."
            )
        # Reîmprospătăm planul cu gândirea apelului care a produs codul final
        # (reîncercarea de patch / rescrierea de rezervă au gândirea lor).
        self._capture_thinking_plan(rel, attempt=attempt, on_log=on_log)
        return code

    # ----- generare incrementală (Faza 3): schelet + loturi ---------------- #
    def write_skeleton(self, rel: str, description: str, requirements: str, project_type: str,
                       project_files: Optional[list[str]] = None,
                       context: Optional[dict[str, str]] = None,
                       project_map: Optional[str] = None,
                       contract: Optional[dict] = None,
                       on_need_file: Optional[Callable[[str], Optional[str]]] = None,
                       on_ask_gemini: Optional[Callable[[str], str]] = None,
                       on_need_func: Optional[Callable[[str], Optional[str]]] = None,
                       on_token: Optional[Callable[[str], None]] = None,
                       cancel: Optional[threading.Event] = None) -> str:
        """Generare schelet compilat (Apelul 0) pentru fișiere mari: semnături + placeholder-e valide."""
        ctx = dict(context or {})
        unavailable: set[str] = set()
        # PR #45: contextul inițial NU numără în plafonul de cereri —
        # cu ≥12 intrări de context, toate cererile noi cădeau peste
        # plafon din prima rundă. `provided` = doar cereri servite.
        provided: set[str] = set()
        current_feedback = ""
        raw = ""
        file_asks = 0
        gemini_asks = 0
        rhythm = RequestRhythm()

        for _ in range(8):  # maxim 4 runde NEED_FILE + 2 runde ASK_GEMINI + generarea finală
            allow_need = (on_need_file is not None) and (file_asks < 4)
            allow_ask = (on_ask_gemini is not None) and (gemini_asks < 2)
            # Layout-urile XML primesc schelet XML (rădăcină + marcaje de secțiune), nu schelet de cod.
            system = QWEN_XML_SKELETON_SYSTEM if rel.lower().endswith(".xml") else QWEN_SKELETON_SYSTEM
            if not allow_need:
                system = "\n".join(line for line in system.splitlines() if "NEED_FILE:" not in line)
            if not allow_ask:
                system = "\n".join(line for line in system.splitlines() if "ASK_GEMINI:" not in line)
            _, prompt = self.build_prompt(
                rel, description, requirements, project_type,
                project_files, ctx, project_map, previous_code=None,
                feedback=current_feedback or None,
                allow_need_file=allow_need, allow_ask_gemini=allow_ask,
                force_full=True, contract=contract,
                thinking_plan=self._plan_prompt_text(rel, focus_text=requirements) or None,
            )
            # Scheletul rămâne mereu pe modelul principal, cu opțiuni de scriere completă.
            raw = self.generate(system, prompt, on_token, cancel,
                                model=self.model, **self._mode_kwargs(False))

            refusal = refusal_problem(raw)
            if refusal:
                raise ModelRefusalError(f"{self._label(self.model)}: {refusal}")

            requested_files = parse_need_files(raw)
            if requested_files:
                if allow_need and not self._rhythm_gate(
                        rhythm, len(requested_files), None):
                    current_feedback = (
                        current_feedback + "\n" + RHYTHM_REFUSAL).strip()
                    continue
                if allow_need:
                    file_asks += 1
                    ctx, note = self._handle_need_file_burst(
                        raw, rel, project_files, project_type, ctx,
                        provided, unavailable, on_need_file, on_need_func,
                        None, "write the skeleton now")
                    if note:
                        current_feedback = (
                            current_feedback + "\n\n" + note).strip()
                    continue
                note = self._need_file_note(
                    [], list(requested_files), "write the skeleton now")
                current_feedback = (current_feedback + "\n" + note).strip()
                continue

            # PR #49: cererile NEED_FUNC directe la schelet se servesc
            # ca în write_file — bibliotecarul aduce fișa, muncitorul
            # scrie scheletul informat, nu ghicește semnături.
            func_requests = parse_need_func(raw)
            if func_requests:
                if not self._rhythm_gate(rhythm, len(func_requests), None):
                    current_feedback = (
                        current_feedback + "\n" + RHYTHM_REFUSAL).strip()
                    continue
                braked = brake_requests(parse_need_requests_raw(raw), provided)
                answers: list[str] = []
                for request in braked["serve"]:
                    answer = on_need_func(request) if on_need_func else None
                    provided.add(request)
                    if answer:
                        answers.append(answer)
                if answers:
                    current_feedback = (
                        current_feedback + "\n\nThe librarian brought:\n"
                        + "\n\n".join(answers)
                        + "\nContinue writing the skeleton; ask for another "
                          "function only if you truly need it."
                    ).strip()
                elif braked["over_cap"]:
                    current_feedback = (
                        current_feedback
                        + "\nRequest limit reached for this task. Write the "
                          "skeleton now with what you already received."
                    ).strip()
                else:
                    current_feedback = (
                        current_feedback
                        + "\nThe library has no card for that. Write the "
                          "skeleton with the compact map and signatures you "
                          "received, or ask for a different function."
                    ).strip()
                continue

            question = parse_ask_gemini(raw)
            if question:
                if allow_ask:
                    gemini_asks += 1
                    hint = on_ask_gemini(question)
                    if hint:
                        current_feedback = (current_feedback + f"\n\nGemini clarification:\n{hint}").strip()
                        continue
                current_feedback = (current_feedback + "\nDo NOT ask more questions; output the skeleton now.").strip()
                continue

            break

        if parse_need_files(raw) or parse_need_func(raw) or parse_ask_gemini(raw):
            raise AgentError(f"{self._label(self.model)} nu a generat scheletul după clarificări.")
        if self.last_looped:
            raise AgentError(f"{self._label(self.model)} a intrat în buclă repetitivă la generarea scheletului.")
        if self.last_truncated:
            raise AgentError(f"Scheletul {self._label(self.model)} a fost trunchiat (limită num_predict atinsă).")
        code = extract_code(raw, rel=rel)
        if not code.strip():
            raise AgentError(f"{self._label(self.model)} a returnat un schelet gol.")
        self._capture_thinking_plan(rel, attempt=1)
        return code

    def implement_increment(self, rel: str, batch: list[str], current_code: str, project_type: str,
                            project_files: Optional[list[str]] = None,
                            context: Optional[dict[str, str]] = None,
                            project_map: Optional[str] = None,
                            contract: Optional[dict] = None,
                            feedback: Optional[str] = None,
                            on_token: Optional[Callable[[str], None]] = None,
                            cancel: Optional[threading.Event] = None,
                            attempt: int = 1,
                            done_symbols: Optional[list[str]] = None,
                            remaining_symbols: Optional[list[str]] = None,
                            on_log: Optional[Callable[[str], None]] = None) -> str:
        """Implementează simbolurile din lot (1–3) prin patch pe placeholder, cu recitire + liste gata/rămas.

        Promptul arată explicit ce e deja scris (nu se rescrie/repetă) și ce a rămas,
        cu simbolurile curente marcate, plus conținutul curent al fișierului — modelul scrie
        o piesă mică, o termină, apoi recitește fișierul înainte de următoarea. Loturile
        de 2–3 simboluri apar la fișierele de legătură (etapa 5), unde clasa întreagă
        ar fi o singură piesă prea mare pentru un singur apel (PR #32)."""
        contract_text = format_contract_compact(contract) if contract else ""
        batch_items = [str(b) for b in (batch or []) if str(b).strip()]
        current_export = batch_items[0] if batch_items else ""
        current_symbol = _export_symbol_name(current_export)
        current_set = set(batch_items)
        done = [str(d) for d in (done_symbols or []) if str(d) not in current_set]
        remaining = [str(r) for r in (remaining_symbols or [])]
        for item in reversed(batch_items):
            if item not in remaining:
                remaining.insert(0, item)
        if not remaining and current_export:
            remaining = [current_export]
        done_text = "\n".join(f"  - {d}" for d in done) or "  (none yet)"
        remaining_lines = []
        for item in remaining:
            mark = "  ← CURRENT SYMBOL — write this one now" if item in current_set else ""
            remaining_lines.append(f"  - {item}{mark}")
        remaining_text = "\n".join(remaining_lines) or "  (none)"
        batch_text = ", ".join(f"`{_export_symbol_name(b)}`" for b in batch_items) or "`?`"
        feedback_text = f"\nFixes to apply:\n{feedback}\n" if feedback else ""
        plan_body = self._plan_prompt_text(
            rel, focus_text=f"{batch_text}\n{feedback or ''}", feedback=feedback or "")
        plan_block = (
            "\nYour saved thinking plan for this file (decisions already made — "
            "start from them; real signatures and review notes override the plan):\n"
            f"{plan_body}\n" if plan_body else "")
        files_text = format_file_index(build_file_index(project_files or [], project_type)) or "(none)"
        prompt = f"""Implement the CURRENT SYMBOL(S) {batch_text} in `{rel}` ({project_type}) — one small piece at a time, complete bodies only.

{contract_text}

ALREADY WRITTEN (finished and verified — do NOT rewrite, repeat, or modify these):
{done_text}

STILL TO WRITE (in order):
{remaining_text}
{feedback_text}{plan_block}
Project file index:
{files_text}
Peer signatures:
{_clip_signature_blocks(project_map or "", 2500) or "(none)"}

Context files:
{_format_context(context or {})}

CURRENT FILE (re-read it carefully before writing — implement only the CURRENT SYMBOL, replace only its placeholder):
```
{_increment_file_view(rel, current_code, current_symbol)}
```
"""
        final_instruction = (
            "\nReturn ONLY SEARCH/REPLACE blocks replacing the placeholder bodies of the "
            "CURRENT SYMBOL(S), each with its COMPLETE working implementation (no empty "
            "bodies, no stubs). Do not touch any other symbol.")
        model = self._pick_model(
            is_patch=True, attempt=attempt,
            estimated_lines=len(current_code.splitlines()),
            has_dependencies=bool(context),
        )

        def _generate_checked(full_prompt: str, _served: bool = False) -> str:
            raw = self.generate(QWEN_INCREMENT_SYSTEM, full_prompt, on_token, cancel,
                                model=model, **self._mode_kwargs(True, model=model))
            refusal = refusal_problem(raw)
            if refusal:
                raise ModelRefusalError(f"{self._label(model)}: {refusal}")
            # PR #52: muncitorul cere fișierul/simbolul curent (chiar din
            # buclă) — cererea se onorează o dată cu excerptul exact al
            # stub-ului curent, apoi ritmul cerere→cod se impune.
            _clean_raw, requested = extract_embedded_requests(raw)
            asks_current = any(
                canonical_request_key(r) == canonical_request_key(rel)
                for r in requested)
            # Cerere pentru alt fisier din context (ex. 2:ui.json,
            # player.py): excerptul exact intra in promptul urmator.
            other_excerpts = []
            for req in requested:
                key = canonical_request_key(req)
                for ctx_rel, ctx_text in (context or {}).items():
                    if canonical_request_key(ctx_rel) == key:
                        other_excerpts.append(
                            f"Exact excerpt of {ctx_rel}:\n```\n"
                            f"{ctx_text[:6000]}\n```")
            if (asks_current or other_excerpts) and not _served:
                stub_text = ""
                for name, body, _start in _function_bodies(current_code, rel):
                    if name == current_symbol:
                        stub_text = body
                        break
                if on_log:
                    on_log(f"📚 Cerere pentru fișierul curent servită o dată "
                           f"cu excerptul exact al lui {current_symbol or rel}; "
                           "acum scrie codul.")
                served_prompt = (
                    full_prompt
                    + "\nYou asked for a file. Exact current text "
                      "of the CURRENT SYMBOL placeholder:\n```\n"
                    + (stub_text or _increment_file_view(
                        rel, current_code, current_symbol))
                    + "\n```\n" + "\n".join(other_excerpts)
                    + "\nRequest limit reached for this task. "
                      "Write the code now with what you already received.\n")
                return _generate_checked(served_prompt, _served=True)
            if self.last_looped or self.last_truncated:
                raise AgentError(f"Increment {self._label(model)} trunchiat sau intrat în buclă repetitivă.")
            if self.last_empty:
                raise AgentError(f"{self._label(model)} a returnat un răspuns gol la increment (după scara anti-trunchiere).")
            return raw

        raw = _generate_checked(prompt + final_instruction)

        def _apply_candidate(candidate_raw: str) -> str:
            candidate_raw, _reqs = extract_embedded_requests(candidate_raw)
            applied = apply_patches(current_code, candidate_raw, rel=rel)
            if sanitize_code_output(applied, rel) == sanitize_code_output(current_code, rel):
                return applied
            # Corp singur, fără antet (cazul storage.py, 2026-12-25: prima
            # linie indentată ajungea la sintaxă ca „unexpected indent"):
            # se îmbină determinist sub semnătura simbolului curent.
            applied_lines = [ln for ln in applied.split("\n") if ln.strip()]
            looks_like_body = bool(applied_lines) and (
                all(ln[:1] in (" ", "\t") for ln in applied_lines)
                or (current_symbol
                    and not re.search(rf"\bdef\s+{re.escape(current_symbol)}\s*\(", applied)
                    and len(applied_lines) < max(3, len(current_code.splitlines()) // 2)
                    and "import " not in applied))
            if looks_like_body and current_symbol:
                spliced = apply_symbol_body(current_code, rel, current_symbol, applied)
                if spliced is not None:
                    if on_log:
                        on_log(f"🧩 Corpul singur pentru {current_symbol} a fost "
                               "îmbinat determinist sub semnătura existentă.")
                    return sanitize_code_output(spliced, rel)
            return applied

        try:
            code = _apply_candidate(raw)
        except PatchError as exc:
            # Aceeași eroare de format nu se reîncearcă identic: o singură
            # reîncercare cu excerptul exact al stub-ului + formatul corect
            # (mismatch PR #33 și patch malformat, aceeași cale).
            if on_log:
                on_log("⚠ Patch-ul nu se potrivește cu fișierul curent — "
                       "reîncerc cu excerptul exact al zonei.")
            stub_text = ""
            for name, body, _start in _function_bodies(current_code, rel):
                if name == current_symbol:
                    stub_text = body
                    break
            if not stub_text:
                search_block = getattr(exc, "search_block", "")
                stub_text = _excerpt_for_failed_search(rel, current_code, search_block, 6000)
            retry_prompt = (
                prompt
                + f"\n{_mismatch_retry_note(exc) if isinstance(exc, PatchMismatchError) else f'Previous reply was not a usable patch: {exc}.'}\n"
                + "Exact current text of the CURRENT SYMBOL placeholder (copy SEARCH lines ONLY from here):\n"
                + f"```\n{stub_text}\n```\n"
                + "Reply with complete blocks only:\n"
                + "<<<<<<< SEARCH\n<exact placeholder lines>\n=======\n"
                + "<complete implementation>\n>>>>>>> REPLACE\n"
                + final_instruction)
            code = _apply_candidate(_generate_checked(retry_prompt))
        if sanitize_code_output(code, rel) == sanitize_code_output(current_code, rel):
            raise IdenticalCodeError(f"Incrementul nu a modificat nimic în `{rel}`.")
        self._capture_thinking_plan(rel, attempt=attempt, on_log=on_log)
        return code

    def implement_xml_section(self, rel: str, batch: list[str], current_code: str, project_type: str,
                              project_files: Optional[list[str]] = None,
                              context: Optional[dict[str, str]] = None,
                              project_map: Optional[str] = None,
                              contract: Optional[dict] = None,
                              feedback: Optional[str] = None,
                              on_token: Optional[Callable[[str], None]] = None,
                              cancel: Optional[threading.Event] = None,
                              attempt: int = 1) -> str:
        """Umple secțiunile XML asignate (ID-uri) prin patch SEARCH/REPLACE pe marcajele SECTION."""
        contract_text = format_contract_compact(contract) if contract else ""
        batch_text = "\n".join(f"  - {b}" for b in batch)
        feedback_text = f"\nFixes to apply:\n{feedback}\n" if feedback else ""
        files_text = format_file_index(build_file_index(project_files or [], project_type)) or "(none)"
        prompt = f"""Fill the CURRENT BATCH of sections in the Android layout `{rel}` ({project_type}).

{contract_text}

CURRENT BATCH (fill ONLY these view IDs):
{batch_text}
{feedback_text}
Project file index:
{files_text}
Peer signatures:
{_clip_signature_blocks(project_map or "", 2500) or "(none)"}

Context files:
{_format_context(context or {})}

Current file:
```
{_clip_middle(current_code, 18000)}
```

Return ONLY SEARCH/REPLACE blocks replacing the <!-- SECTION: <id> --> marker + placeholder element of the CURRENT BATCH sections with the complete real elements. Keep the XML well-formed."""
        model = self._pick_model(
            is_patch=True, attempt=attempt,
            estimated_lines=len(current_code.splitlines()),
            has_dependencies=bool(context),
        )
        raw = self.generate(QWEN_XML_INCREMENT_SYSTEM, prompt, on_token, cancel,
                            model=model, **self._mode_kwargs(True, model=model))
        refusal = refusal_problem(raw)
        if refusal:
            raise ModelRefusalError(f"{self._label(model)}: {refusal}")
        if self.last_looped or self.last_truncated:
            raise AgentError(f"Secțiune XML {self._label(model)} trunchiată sau intrată în buclă repetitivă.")
        if self.last_empty:
            raise AgentError(f"{self._label(model)} a returnat un răspuns gol la secțiunea XML (după scara anti-trunchiere).")
        code = apply_patches(current_code, raw, rel=rel)
        if sanitize_code_output(code, rel) == sanitize_code_output(current_code, rel):
            raise IdenticalCodeError(f"Secțiunea XML nu a modificat nimic în `{rel}`.")
        return code

    # ----- reparație Gradle (Faza 3) --------------------------------------- #
    def fix_gradle_errors(self, rel: str, errors: list[str], current_code: str,
                          android_spec: dict,
                          contract: Optional[dict] = None,
                          context: Optional[dict[str, str]] = None,
                          project_map: str = "",
                          project_files: Optional[list[str]] = None,
                          on_token: Optional[Callable[[str], None]] = None,
                          cancel: Optional[threading.Event] = None,
                          attempt: int = 1,
                          on_log: Optional[Callable[[str], None]] = None) -> str:
        """Corecție punctuală pe erorile Gradle ale unui fișier, prin patch SEARCH/REPLACE."""
        contract_text = format_contract_compact(contract) if contract else ""
        errors_text = "\n".join(f"- {e}" for e in errors[:12])
        # PR #39: erorile se traduc în sarcini simple, una câte una, în
        # engleză, cu linia exactă și reparația numită — nu zidul de erori.
        from munca_usoara import repair_tasks_block
        tasks_block = repair_tasks_block(errors)
        index_text = format_file_index(build_file_index(project_files or [], "Android"))
        index_block = f"\nProject file index:\n{index_text}\n" if index_text else ""
        # PR #33: fișierul curent intră întreg sau ca excerpt exact pe zonele
        # erorilor — niciodată tăiat din mijloc (modelul ghicea textul lipsă).
        if len(current_code) <= 20000:
            file_block = f"Current file:\n```\n{current_code}\n```"
        else:
            file_block = ("Current file (EXACT excerpt: the map lists every function "
                          "with its lines; copy SEARCH text ONLY from the verbatim blocks):\n"
                          f"```\n{_exact_excerpt(rel, current_code, errors_text, 20000)}\n```")
        plan_body = self._plan_prompt_text(rel, focus_text=errors_text)
        plan_block = (
            "\nYour saved thinking plan for this file (decisions already made — "
            "start from them; real signatures and the errors above override the plan):\n"
            f"{_clip(plan_body, THINKING_PLAN_CHAR_LIMIT)}\n" if plan_body else "")
        prompt_head = f"""Fix the Gradle compilation errors in `{rel}`.

Android spec (immutable):
{json.dumps(android_spec, ensure_ascii=False, indent=2)}

{contract_text}

Gradle errors for this file:
{errors_text}
{tasks_block}
{index_block}
Peer signatures:
{_clip_signature_blocks(project_map, 2500) or "(none)"}
{external_api_facts_for(rel, current_code, errors_text, contract_text)}

Context files:
{_format_context(context or {})}

{file_block}
{plan_block}"""
        final_line = "\nReturn ONLY SEARCH/REPLACE blocks fixing the listed errors."
        model = self._pick_model(
            is_patch=True, attempt=attempt,
            estimated_lines=len(current_code.splitlines()),
            has_dependencies=bool(context),
        )

        def _generate_checked(prompt: str) -> str:
            raw = self.generate(QWEN_GRADLE_FIX_SYSTEM, prompt, on_token, cancel,
                                model=model, **self._mode_kwargs(True, model=model))
            refusal = refusal_problem(raw)
            if refusal:
                raise ModelRefusalError(f"{self._label(model)}: {refusal}")
            if self.last_looped or self.last_truncated:
                raise AgentError(f"Corecția Gradle {self._label(model)} a fost trunchiată sau a intrat în buclă.")
            if self.last_empty:
                raise AgentError(f"{self._label(model)} a returnat un răspuns gol la corecția Gradle (după scara anti-trunchiere).")
            return raw

        raw = _generate_checked(prompt_head + final_line)
        try:
            code = apply_patches(current_code, raw, rel=rel)
        except PatchMismatchError as exc:
            # PR #33: o singură reîncercare cu excerptul exact al zonei vizate.
            if on_log:
                on_log("⚠ Patch-ul nu se potrivește cu fișierul curent — "
                       "reîncerc cu excerptul exact al zonei.")
            zone = _excerpt_for_failed_search(rel, current_code, exc.search_block, 6000)
            retry_prompt = (
                prompt_head
                + f"\n{_mismatch_retry_note(exc)}\n"
                + "Exact current text of the zone to edit (copy SEARCH lines ONLY from here):\n"
                + f"```\n{zone}\n```\n"
                + final_line)
            code = apply_patches(current_code, _generate_checked(retry_prompt), rel=rel)
        if sanitize_code_output(code, rel) == sanitize_code_output(current_code, rel):
            raise IdenticalCodeError(f"Corecția Gradle nu a modificat `{rel}`.")
        self._capture_thinking_plan(rel, attempt=attempt, on_log=on_log)
        return code
