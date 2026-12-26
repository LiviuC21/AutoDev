"""Școala muncitorului + ideile creierelor judecate de Liviu (PR #40).

Un singur modul curat, o singură responsabilitate: mecanismele pure care
îi ușurează munca modelului local mic, din ideile lui Gemini și Claude
judecate una câte una de Liviu (2026-12-22). Tot ce primește modelul e
în engleză; jurnalul pentru Liviu rămâne în română.

Ce ține modulul:
- ȘCOALA (ideea lui Liviu, în locul bancului de probă): lecții per
  limbaj (Android/Kotlin întâi) + notițele muncitorului — ce a învățat
  din fiecare fișier confirmat și eroare reparată — într-un fișier al
  lui, indexat în ChromaDB de bibliotecar, regăsit semantic. Doar
  învățături confirmate intră (regula fișei-adevăr, PR #38).
- Buget de context verificat la fiecare apel (C3), editare pe simbol —
  modelul scrie doar corpul funcției (C4+G1), logică pură separată de
  platformă (C5), candidați multipli la funcțiile grele (C6), reluare
  cu mintea curată + funcția grea spartă în bucăți (C7+G2), prefix de
  prompt înghețat (C8+G4), gândire care expiră (C9).
- Efort automat, hard pe fișierele grele cu tokeni mult mai mulți (G3,
  întărit de Liviu; setările lui explicite bat automatul), tăierea
  zgomotului (G5), micro-contract per funcție (G6), Gotcha Cards (G7),
  grupare după înrudire cu plafon mic (G8), teste proprii anunțate, nu
  impuse (G9+G10 respinse ca poartă), chei magice în dicționar (G11),
  NEED_FACT (G12), VRAM doar dacă există și cu bifă (G13, regula lui
  Liviu) + repeat_penalty neutru la cod.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Callable, Optional

# --------------------------------------------------------------------------- #
# Școala: lecții per limbaj + notițele muncitorului
# --------------------------------------------------------------------------- #

SCHOOL_DIRNAME = ".autodev/scoala"
NOTES_FILENAME = "notite.md"

#: Lecțiile școlii, în engleza modelului. Android/Kotlin întâi (cererea
#: lui Liviu: „mai ales android studio, ca să-i fie mai ușor").
LESSONS: dict[str, str] = {
    "android": (
        "Android/Kotlin lessons:\n"
        "- One visible section at a time; hide the others with View.GONE.\n"
        "- Every search field needs a visible trigger (magnifier button + IME action).\n"
        "- Long work (network, yt-dlp, files) runs on Dispatchers.IO inside "
        "try/catch; results return to the main thread before touching views.\n"
        "- A singleton object is used directly, never constructed: YtdlManager.initEngine(...).\n"
        "- ViewBinding needs buildFeatures.viewBinding = true and an id on every <include>.\n"
        "- Verify the real file exists on disk before reporting a download as done."
    ),
    "android-python": (
        "Android (Python -> APK) lessons:\n"
        "- You write ONLY Python + ui.json + app.json; the factory robot "
        "packages the APK with a fixed template. Never write Kotlin/XML/Gradle.\n"
        "- Every button action names a real function in main.py; actions take "
        "a JSON string of screen values and return a JSON string.\n"
        "- The user chose the app type and theme; write those exact words in "
        "app.json/ui.json and let the template do the design."
    ),
    "python": (
        "Python lessons:\n"
        "- Preview/dry-run first, apply second; never move hidden or system files by default.\n"
        "- History must accumulate, not overwrite: undo must survive a second apply.\n"
        "- Report real numbers from the work done, never placeholders like 0.00 MB."
    ),
    "java": (
        "Java lessons:\n"
        "- Check null before dereferencing; close resources with try-with-resources.\n"
        "- Keep platform/UI code thin; put calculations in pure, testable methods."
    ),
    "cpp": (
        "C++ lessons:\n"
        "- RAII: every resource has an owner; no raw new without a matching owner.\n"
        "- Check bounds before indexing; prefer std::string/std::vector over raw arrays."
    ),
    "web": (
        "Web lessons:\n"
        "- Every button must do something visible; show loading and error states.\n"
        "- Escape user text before inserting it into the page."
    ),
}


def language_for(rel: str, project_type: str = "") -> str:
    """Limbajul școlii pentru un fișier (Android întâi la Kotlin)."""
    low = (rel or "").lower()
    ptype = (project_type or "").strip().lower()
    # «Android» = drumul nou Python -> APK; lecțiile Kotlin rămân doar
    # pentru ruta veche explicită și fișierele .kt/.kts reale.
    if ptype in ("android", "python-android"):
        return "android-python"
    if ptype == "android (kotlin vechi)" or low.endswith((".kt", ".kts")) \
            or "androidmanifest" in low:
        return "android"
    if low.endswith(".py"):
        return "python"
    if low.endswith(".java"):
        return "java"
    if low.endswith((".cpp", ".cc", ".cxx", ".h", ".hpp")):
        return "cpp"
    if low.endswith((".html", ".css", ".js", ".ts")):
        return "web"
    return ""


def lesson_block(rel: str, project_type: str = "") -> str:
    """Lecția de limbaj pentru prompt (engleză, scurtă)."""
    lang = language_for(rel, project_type)
    if not lang:
        return ""
    return ("School lesson for this language — patterns already proven "
            f"in this factory:\n{LESSONS[lang]}")


class School:
    """Notițele muncitorului: ce a învățat, confirmat, regăsibil.

    Fișierul de notițe e al lui, cum și-l dorește: linii scurte în
    engleză, câte una per învățătură confirmată. Bibliotecarul îl
    indexează în ChromaDB (cârligul `index_text`), ca notița să fie
    găsită ușor, după sens, la sarcini viitoare.
    """

    def __init__(self, project_dir: str,
                 index_text: Optional[Callable[[str, str], None]] = None):
        self.project_dir = Path(project_dir)
        self.index_text = index_text

    @property
    def notes_path(self) -> Path:
        return self.project_dir / SCHOOL_DIRNAME / NOTES_FILENAME

    def notes(self) -> list[str]:
        try:
            text = self.notes_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        return [ln[2:].strip() for ln in text.splitlines()
                if ln.startswith("- ") and ln[2:].strip()]

    def learn(self, note: str, confirmed: bool = False) -> bool:
        """Notează o învățătură DOAR dacă e confirmată (fișa-adevăr).

        Întoarce True dacă notița e nouă și a fost scrisă + indexată.
        """
        note = " ".join(str(note or "").split())[:300]
        if not note or not confirmed:
            return False
        if note.lower() in {n.lower() for n in self.notes()}:
            return False
        try:
            self.notes_path.parent.mkdir(parents=True, exist_ok=True)
            with self.notes_path.open("a", encoding="utf-8") as fh:
                fh.write(f"- {note}\n")
        except OSError:
            return False
        if self.index_text is not None:
            try:
                self.index_text(f"scoala::{hashlib.sha1(note.encode()).hexdigest()[:12]}",
                                note)
            except Exception:  # noqa: BLE001 — indexul e ajutor, nu poartă
                pass
        return True

    def recall(self, query: str, limit: int = 3) -> list[str]:
        """Notițele relevante pentru sarcină (determinist; semanticul e
        treaba bibliotecarului peste același fișier indexat)."""
        words = {w for w in re.findall(r"[a-z0-9]+", (query or "").lower())
                 if len(w) > 2}
        scored = []
        for note in self.notes():
            hits = len(words & set(re.findall(r"[a-z0-9]+", note.lower())))
            if hits:
                scored.append((hits, note))
        scored.sort(key=lambda item: -item[0])
        return [note for _, note in scored[:limit]]

    def recall_block(self, query: str) -> str:
        found = self.recall(query)
        if not found:
            return ""
        lines = "\n".join(f"- {n}" for n in found)
        return ("From your own school notes (lessons you already proved):\n"
                + lines)


def lesson_from_confirmed(rel: str, confirmed_names: list[str],
                          source: str = "") -> str:
    """Notița născută dintr-un fișier confirmat (engleză, o linie)."""
    names = ", ".join(confirmed_names[:4])
    if not names:
        return ""
    return (f"In {Path(rel).name}, the confirmed pattern that worked: "
            f"{names} ({source or 'verified'}). Reuse the same shape.")


# --------------------------------------------------------------------------- #
# C3: buget de context verificat la fiecare apel
# --------------------------------------------------------------------------- #

#: Plafoane per secțiune de prompt (tokeni estimați, ~3 caractere/token).
SECTION_CAPS: dict[str, int] = {
    "system": 2500, "rules": 2500, "map": 1200, "dictionary": 600,
    "example": 1500, "skeleton": 800, "contract": 2500, "context": 4000,
    "feedback": 2000, "task": 1500,
}


def estimate_tokens(text: str) -> int:
    return max(0, len(text or "") // 3)


def context_budget_audit(sections: dict[str, str], num_ctx: int,
                         num_predict: int) -> dict:
    """Tokeni de intrare per secțiune + avertismente (jurnal, română).

    Verifică și num_ctx: dacă promptul + ieșirea depășesc fereastra,
    Ollama ar tăia promptul în tăcere — avertismentul spune asta tare.
    """
    per_section = {name: estimate_tokens(text)
                   for name, text in (sections or {}).items()}
    warnings: list[str] = []
    for name, tokens in per_section.items():
        cap = SECTION_CAPS.get(name)
        if cap is not None and tokens > cap:
            warnings.append(
                f"⚠ Buget context: secțiunea {name} are ~{tokens} tokeni, "
                f"peste plafonul de {cap} — atenția muncitorului se diluează.")
    total = sum(per_section.values())
    if num_ctx and total + max(0, num_predict) > num_ctx:
        warnings.append(
            f"⚠ Buget context: prompt ~{total} + ieșire {num_predict} "
            f"depășesc num_ctx={num_ctx} — Ollama ar tăia promptul în "
            "tăcere; mărește contextul sau scurtează secțiunile.")

    return {"per_section": per_section, "total": total, "warnings": warnings}


# --------------------------------------------------------------------------- #
# PR #41: bugetul tăiat determinist + frâna pe cereri
# --------------------------------------------------------------------------- #

#: Ordinea sacrificiului la tăiere: ajutorul opțional pleacă întâi,
#: sarcina exactă nu pleacă niciodată.
_TRIM_PRIORITY = ("example", "skeleton", "dictionary", "map", "context",
                  "feedback", "contract", "rules", "system")


#: Blocuri obligatorii în system (PR #43): formatul de ieșire și
#: protocolul de cereri nu se taie niciodată — tăierea din mijloc le
#: ștergea 100% (verificarea în trei, 2026-12-23) și muncitorul
#: răspundea gol, fără ieșire validă.
_MANDATORY_MARKERS = ("NEED_FUNC", "NEED_FILE", "NEED_FACT", "SEARCH",
                      "ALREADY_IMPLEMENTED", "RHYTHM IS MANDATORY",
                      "ask WHILE you write", "one request, then code")


def _split_blocks(text: str) -> list[str]:
    """Blocuri întregi: paragrafe separate de linie goală; liniile
    unei liste rămân cu blocul lor."""
    blocks: list[str] = []
    current: list[str] = []
    for line in (text or "").splitlines():
        if not line.strip() and current:
            blocks.append("\n".join(current))
            current = []
        elif line.strip() or current:
            current.append(line)
    if current:
        blocks.append("\n".join(current))
    return blocks


def _is_mandatory_block(block: str) -> bool:
    return any(marker in block for marker in _MANDATORY_MARKERS)


def _trim_text_to_tokens(text: str, cap_tokens: int,
                         mandatory: bool = False) -> tuple[str, bool]:
    """Taie la plafon pe blocuri întregi. Întoarce (text, depășire).

    Blocurile obligatorii (format SEARCH, cereri, ritm,
    ALREADY_IMPLEMENTED) rămân întregi chiar peste plafon — depășirea
    se raportează, nu se taie tăcut. Restul cade bloc cu bloc, de la
    coadă spre cap, până încape. Capul și coada sarcinii se păstrează.
    """
    limit = max(0, cap_tokens) * 3
    if len(text or "") <= limit:
        return text or "", False
    blocks = _split_blocks(text)
    if not blocks:
        return "", False
    if len(blocks) == 1 and len(blocks[0]) > limit:
        if mandatory and _is_mandatory_block(blocks[0]):
            # PR #52: system-ul e un singur bloc (~4000 tokeni) cu
            # regulile obligatorii printre cele optionale. Pastram
            # liniile obligatorii + capul, optionalele intrau cat incap:
            # regulile obligatorii nu se taie, dar incap in plafon.
            lines = blocks[0].splitlines()
            keep_idx = {i for i, ln in enumerate(lines)
                        if _is_mandatory_block(ln)}
            keep_idx.update(range(min(3, len(lines))))
            size = sum(len(lines[i]) + 1 for i in keep_idx)
            for i, ln in enumerate(lines):
                if i in keep_idx:
                    continue
                if size + len(ln) + 1 <= limit:
                    keep_idx.add(i)
                    size += len(ln) + 1
            out = "\n".join(lines[i] for i in sorted(keep_idx))
            return out, len(out) > limit
        marker = "\n[... trimmed by the context budget ...]\n"
        keep = max(0, limit - len(marker))
        head = keep * 2 // 3
        return (blocks[0][:head] + marker
                + blocks[0][-(keep - head):])[:limit], False
    if mandatory:
        keep = [b for b in blocks if _is_mandatory_block(b)]
        optional = [b for b in blocks if not _is_mandatory_block(b)]
        # Capul (identitatea sarcinii) rămâne; opționalele intră doar
        # cât încap după obligatorii.
        head = blocks[0] if blocks[0] not in keep else ""
        chosen = ([head] if head else []) + keep
        size = len("\n\n".join(chosen))
        for block in optional:
            if block == head:
                continue
            if size + len(block) + 2 <= limit:
                chosen.append(block)
                size += len(block) + 2
        # Ordinea originală se păstrează (prefix stabil).
        chosen_set = set(id(b) for b in chosen)
        out = "\n\n".join(b for b in blocks if id(b) in chosen_set)
        return out, len(out) > limit
    # Sarcina: capul (cerințe+contract+hartă) și coada (instrucțiunea
    # exactă) rămân; mijlocul poartă tăierea, bloc cu bloc.
    marker = "[... trimmed by the context budget: middle context omitted ...]"
    head_budget = limit * 2 // 5
    tail_budget = limit - head_budget - len(marker) - 4
    head_blocks: list[str] = []
    size = 0
    for block in blocks:
        if size + len(block) + 2 > head_budget:
            if not head_blocks and head_budget > 0:
                head_blocks.append(block[:head_budget])
            break
        head_blocks.append(block)
        size += len(block) + 2
    tail_blocks: list[str] = []
    size = 0
    for block in reversed(blocks[len(head_blocks):]):
        if size + len(block) + 2 > tail_budget:
            if not tail_blocks and tail_budget > 0:
                tail_blocks.insert(0, block[-tail_budget:])
            break
        tail_blocks.insert(0, block)
        size += len(block) + 2
    if not tail_blocks and blocks:
        tail_blocks = [blocks[-1][-max(0, tail_budget):]]
    out = "\n\n".join(head_blocks + [marker] + tail_blocks)
    return out, len(out) > limit


def trim_context_sections(sections: dict[str, str],
                          caps: Optional[dict[str, int]] = None,
                          preserve: tuple[str, ...] = ("task",)) -> dict:
    """Reduce secțiunile la plafoane pe blocuri întregi (PR #43).

    Înainte (PR #41) tăierea păstra începutul și sfârșitul textului:
    mijlocul system-ului cădea, inclusiv regula bibliotecarului și
    SEARCH exact (măsurat 100%), iar muncitorul răspundea gol. Acum:
    blocurile obligatorii nu se taie niciodată, ajutorul opțional
    cade întâi, sarcina își păstrează capul și coada, iar dacă
    obligatoriile singure depășesc plafonul, `overflow` o spune tare
    în jurnal în loc de tăiere tăcută.
    """
    caps = dict(SECTION_CAPS if caps is None else caps)
    out = dict(sections or {})
    sacrificed: list[str] = []
    overflow: list[str] = []
    for name in _TRIM_PRIORITY + tuple(out):
        if name not in out:
            continue
        cap = caps.get(name)
        if cap is None or estimate_tokens(out[name]) <= cap:
            continue
        trimmed, over = _trim_text_to_tokens(
            out[name], cap, mandatory=name in ("system", "rules"))
        out[name] = trimmed
        sacrificed.append(name)
        if over:
            overflow.append(name)
    per_section = {n: estimate_tokens(t) for n, t in out.items()}
    return {"sections": out, "per_section": per_section,
            "total": sum(per_section.values()), "sacrificed": sacrificed,
            "overflow": overflow}


def canonical_request_key(request: str) -> str:
    """Cheia canonică a unei cereri (PR #45).

    `togglePlayPause` și `MusicPlayerManager.togglePlayPause` sunt
    aceeași cerere; căile de fișier își păstrează forma întreagă.
    """
    req = " ".join(str(request or "").strip().split())
    # PR #52: marcajele Harmony scurse nu fac cereri distincte.
    req = re.sub(r"<\|[^|>]+\|>(?:analysis|commentary|final)?", " ", req)
    req = " ".join(req.split()).strip(" ?`'\"")
    low = req.lower()
    # PR #52: main.py:action_play_pause, main.py 1-200 si
    # main.py:full_file sunt aceeasi cerere de fisier curent.
    m = re.match(r"^([\w./-]+\.[a-z0-9]{1,5})(?::[\w$]+|\s+\d+-\d+)?$", low)
    if m:
        return m.group(1)
    if "/" in req or "\\" in req or re.search(r"\.[a-z0-9]{1,5}(:|$)", low):
        return low
    leaf = req.rsplit(".", 1)[-1].strip()
    if re.fullmatch(r"[A-Za-z_]\w*", leaf):
        return leaf.lower()
    return low


#: Plafoane de cereri (PR #41): distincte per sarcină + totale per apel.
MAX_DISTINCT_REQUESTS = 12
MAX_REQUESTS_PER_CALL = 6


def brake_requests(requests: list[str], already_served: set[str],
                   distinct_cap: int = MAX_DISTINCT_REQUESTS,
                   per_call_cap: int = MAX_REQUESTS_PER_CALL) -> dict:
    """Frâna pe rafala de cereri NEED_FUNC/NEED_FILE/NEED_FACT (PR #41).

    Cazul real (WizMusic, 2026-12-23): aceeași funcție cerută de zeci
    de ori într-un răspuns, până la buclă. Duplicatele se taie
    determinist, cererile deja servite nu se mai servesc, distinctele
    per sarcină și totalul per apel au plafon. Ce trece de plafon nu
    se servește: modelul scrie cod cu ce are deja.
    """
    served_before = {canonical_request_key(r) for r in (already_served or set())}
    seen: set[str] = set()
    to_serve: list[str] = []
    duplicates = 0
    over_cap: list[str] = []
    distinct_so_far = len(served_before)
    for raw in requests or []:
        req = str(raw or "").strip()
        if not req:
            continue
        key = canonical_request_key(req)
        if key in seen or key in served_before:
            duplicates += 1
            continue
        seen.add(key)
        if len(to_serve) >= per_call_cap or distinct_so_far >= distinct_cap:
            over_cap.append(req)
            continue
        to_serve.append(req)
        distinct_so_far += 1
    return {"serve": to_serve, "duplicates": duplicates,
            "over_cap": over_cap}


def classify_empty_response(text: str, done_reason: str = "",
                            eval_count: Optional[int] = None,
                            thinking: str = "") -> str:
    """Clasificarea răspunsului gol (PR #43, consens Gemini+Claude).

    Golul nu e o singură eroare: 0 tokeni generați (context/stop),
    gândire fără conținut final (buget/instrucțiuni), text fără bloc
    valid (parser) sau bloc valid respins de verificator se repară
    diferit și se jurnalizează diferit.
    """
    if (text or "").strip():
        return "text_without_valid_block"
    if eval_count == 0:
        return "zero_tokens"
    if (thinking or "").strip():
        return "thinking_without_content"
    if done_reason == "length":
        return "budget_exhausted"
    return "empty_stop"


EMPTY_KIND_RO = {
    "zero_tokens": "0 tokeni generați (context plin sau stop prematur)",
    "thinking_without_content": "gândire fără conținut final (bugetul/instrucțiunile au lăsat muncitorul fără ieșire validă)",
    "budget_exhausted": "buget epuizat înainte de cod",
    "empty_stop": "oprire goală fără cauză numită de Ollama",
    "text_without_valid_block": "text generat fără bloc valid (parser)",
}


_ALREADY_RE = re.compile(
    r"^\s*ALREADY_IMPLEMENTED\s*:\s*(R\d+)\s*(?:\|\s*(.+))?$",
    re.I | re.M)


def parse_already_implemented(raw: str) -> dict[str, list[str]]:
    """`ALREADY_IMPLEMENTED: R1 | linia-dovadă exactă` (PR #44).

    Ieșirea validă pentru cerința deja bună: muncitorul nu mai e
    silit să schimbe cod corect ca să fie crezut; dovada e linia
    existentă, verificată determinist în cod.
    """
    out: dict[str, list[str]] = {}
    for match in _ALREADY_RE.finditer(raw or ""):
        rid = match.group(1).upper()
        evidence = (match.group(2) or "").strip().strip("`")
        out.setdefault(rid, [])
        if evidence and evidence not in out[rid]:
            out[rid].append(evidence)
    return out


def evidence_lines_exist(code: str, evidence: list[str]) -> bool:
    """Liniile-dovadă există cu adevărat în cod (normalizat pe spații)."""
    if not evidence:
        return False
    haystack = " ".join((code or "").split())
    return all(" ".join(str(e).split()) in haystack for e in evidence if str(e).strip())


#: Ritm cerere–cod (PR #41, precizarea lui Liviu 2026-12-23 14:21):
#: „era vorba sa ceara acele fisere in timp ce scrie cod ca sa fie mai
#: atent" — cere o funcție, scrie cod, cere alta. Plafonul e de runde
#: de cereri fără cod între ele; peste el cererile se închid până la
#: primul cod/patch.
MAX_REQUEST_ROUNDS_WITHOUT_CODE = 3

RHYTHM_REFUSAL = (
    "Request rhythm: you asked several times without writing code "
    "between requests. Requests are closed now. Write the code or "
    "patch first with what you already received, then ask for the "
    "next function while you write.")


class RequestRhythm:
    """Frâna de ritm: cerere → cod → cerere, impusă mecanic.

    `ask()` întoarce True dacă runda de cereri se servește; după
    plafonul de runde fără cod întoarce False (refuz, cu mesajul
    RHYTHM_REFUSAL pentru model). `wrote_code()` resetează ritmul și
    întoarce câte cereri au fost servite înainte de cod, pentru
    jurnalul „ritm respectat".
    """

    def __init__(self, cap: int = MAX_REQUEST_ROUNDS_WITHOUT_CODE):
        self.cap = cap
        self.rounds_without_code = 0
        self.served_without_code = 0
        self.refusals = 0

    def ask(self, served: int = 1) -> bool:
        if self.rounds_without_code >= self.cap:
            self.refusals += 1
            return False
        self.rounds_without_code += 1
        self.served_without_code += max(0, served)
        return True

    def wrote_code(self) -> int:
        served = self.served_without_code
        self.rounds_without_code = 0
        self.served_without_code = 0
        return served


# --------------------------------------------------------------------------- #
# C4+G1: editare pe simbol — modelul scrie doar corpul funcției
# --------------------------------------------------------------------------- #

_BODY_RE = re.compile(r"^\s*BODY:\s*([A-Za-z_]\w*)\s*\n(.*)\Z", re.S)


def parse_symbol_body(raw: str) -> Optional[tuple[str, str]]:
    """`BODY: nume` + corpul nou. Semnătura/importurile rămân ale fabricii."""
    match = _BODY_RE.match(raw or "")
    if not match:
        return None
    body = match.group(2).strip("\n")
    # Scoate un eventual gard de cod din jurul corpului.
    body = re.sub(r"^```[a-zA-Z]*\n", "", body)
    body = re.sub(r"\n```\s*$", "", body)
    return match.group(1), body


def _brace_span(lines: list[str], start: int) -> Optional[tuple[int, int]]:
    depth = 0
    opened = False
    for idx in range(start, len(lines)):
        for ch in lines[idx]:
            if ch == "{":
                depth += 1
                opened = True
            elif ch == "}":
                depth -= 1
                if opened and depth == 0:
                    return start, idx
    return None


def apply_symbol_body(code: str, rel: str, name: str, body: str) -> Optional[str]:
    """Îmbină determinist corpul nou în funcția existentă.

    Fabrica păstrează semnătura, importurile și restul fișierului;
    modelul a scris doar interiorul. None = simbolul nu s-a găsit
    (apelantul cade pe patch-ul SEARCH de rezervă).
    """
    if not code or not name:
        return None
    lines = code.split("\n")
    decl = re.compile(rf"\b(?:fun|def|void|int|bool|String|Unit)\s+{re.escape(name)}\s*\(")
    start = next((i for i, ln in enumerate(lines) if decl.search(ln)), None)
    if start is None:
        return None
    indent = re.match(r"\s*", lines[start]).group(0)
    body_lines = [ln.rstrip() for ln in body.strip("\n").split("\n")]
    # Indentarea relativă a corpului se păstrează (if/for imbricate nu se
    # aplatizează): se taie doar prefixul comun, restul rămâne cum l-a scris.
    nonblank = [ln for ln in body_lines if ln.strip()]
    common = min((len(ln) - len(ln.lstrip()) for ln in nonblank), default=0)
    body_lines = [ln[common:] if ln.strip() else "" for ln in body_lines]
    if rel.endswith(".py"):
        end = start + 1
        while end < len(lines) and (not lines[end].strip()
                                    or lines[end].startswith(indent + " ")
                                    or lines[end].startswith(indent + "\t")):
            end += 1
        inner = indent + "    "
        new_body = [inner + ln if ln.strip() else "" for ln in body_lines]
        return "\n".join(lines[:start + 1] + new_body + lines[end:])
    span = _brace_span(lines, start)
    if span is None:
        return None
    _, close = span
    inner = indent + "    "
    new_body = [inner + ln if ln.strip() else "" for ln in body_lines]
    header = lines[start]
    if "{" not in header:
        header = header.rstrip() + " {"
    return "\n".join(lines[:start] + [header] + new_body
                     + [indent + "}"] + lines[close + 1:])


# --------------------------------------------------------------------------- #
# C5: logică pură separată de platformă
# --------------------------------------------------------------------------- #

_PLATFORM_IMPORTS = ("android.", "androidx.", "java.awt", "javax.swing",
                     "org.lwjgl", "com.badlogic.gdx")


def is_pure_logic_file(rel: str) -> bool:
    stem = Path(rel or "").stem.lower()
    return any(tag in stem for tag in ("logic", "core", "engine", "rules",
                                       "model", "state", "calc"))


def pure_logic_problems(rel: str, code: str) -> list[str]:
    """Fișierul de logică pură nu importă platforma (testabil rapid,
    bun și pentru jocuri: regulile jocului fără motorul grafic)."""
    if not is_pure_logic_file(rel):
        return []
    problems = []
    for line in (code or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(("import ", "from ")) and any(
                marker in stripped for marker in _PLATFORM_IMPORTS):
            problems.append(
                f"Pure-logic file {rel} imports the platform "
                f"({stripped}); move calculations/state here without "
                "framework types, keep the platform layer thin.")
    return problems


# --------------------------------------------------------------------------- #
# C6: candidați multipli la funcțiile grele
# --------------------------------------------------------------------------- #

def choose_candidate(candidates: list[str],
                     checker: Callable[[str], list[str]]) -> tuple[int, list[str]]:
    """Alege candidatul cu cele mai puține probleme (plase/verificare).

    Întoarce (index, problemele candidatului ales). Timpul nu contează,
    deci la funcțiile grele fabrica poate cere variante independente.
    """
    best_idx, best_problems = -1, None
    for idx, candidate in enumerate(candidates or []):
        problems = list(checker(candidate) or [])
        if best_problems is None or len(problems) < len(best_problems):
            best_idx, best_problems = idx, problems
            if not problems:
                break
    return best_idx, best_problems or []


# --------------------------------------------------------------------------- #
# C7+G2: reluare cu mintea curată + funcția grea spartă în bucăți
# --------------------------------------------------------------------------- #

def fresh_restart_note(failures: list[str]) -> str:
    """Lecția de un rând care rămâne după ce încercările greșite ies
    din context (engleză, pentru model)."""
    cleaned = [" ".join(str(f).split())[:160] for f in failures or [] if str(f).strip()]
    if not cleaned:
        return ""
    return ("Fresh start: previous attempts failed because: "
            + "; ".join(cleaned[-2:])
            + ". Forget those attempts; write it a different, simpler way.")


def split_function_plan(name: str, requirements: str = "") -> list[str]:
    """Funcția grea se sparge în funcții mici, fiecare cu o treabă.

    Liviu: „funcția să se spargă în 2 sau mai multe ca să-i fie mai
    ușor" — planul numește bucățile în engleză, în ordine.
    """
    base = name or "work"
    steps = [f"{base}Prepare (gather and validate the inputs)",
             f"{base}Core (the main calculation or action, pure if possible)",
             f"{base}Finish (publish the result and update the UI/state)"]
    if len(requirements or "") < 200:
        steps = steps[:2]
    return steps


def split_block(name: str, requirements: str = "") -> str:
    plan = split_function_plan(name, requirements)
    lines = "\n".join(f"- {step}" for step in plan)
    return ("This function is heavy: split it into small helper "
            f"functions, one job each, then call them in order:\n{lines}")


# --------------------------------------------------------------------------- #
# C8+G4: prefix de prompt înghețat (KV-cache refolosit)
# --------------------------------------------------------------------------- #

#: Ordinea stabilă a secțiunilor: partea fixă întâi, identică octet cu
#: octet, sarcina variabilă la final, unde atenția e proaspătă.
STABLE_ORDER = ("system", "rules", "lesson", "map", "dictionary",
                "example", "skeleton", "contract", "context", "feedback",
                "task")


def assemble_prompt(sections: dict[str, str]) -> str:
    parts = []
    for name in STABLE_ORDER:
        text = (sections or {}).get(name, "")
        if text:
            parts.append(text.rstrip())
    for name in sorted(set(sections or {}) - set(STABLE_ORDER)):
        if sections[name]:
            parts.append(sections[name].rstrip())
    return "\n\n".join(parts)


def prompt_prefix_fingerprint(sections: dict[str, str]) -> str:
    """Amprenta părții stabile: aceeași amprentă = cache refolosibil."""
    stable = "\n\n".join((sections or {}).get(name, "").rstrip()
                          for name in STABLE_ORDER[:-1]
                          if (sections or {}).get(name))
    return hashlib.sha1(stable.encode()).hexdigest()[:12]


# --------------------------------------------------------------------------- #
# C9: memoria gândirii expiră
# --------------------------------------------------------------------------- #

def expire_thinking_plan(plan: Optional[dict],
                         contradicted: Optional[list[str]] = None) -> dict:
    """Deciziile contrazise se ȘTERG (nu doar se marchează), iar cele
    neconfirmate de codul bun nu supraviețuiesc ca adevăr."""
    plan = dict(plan or {})
    decisions = [dict(d) for d in plan.get("decisions", []) if isinstance(d, dict)]
    bad = {str(c).lower() for c in contradicted or []}
    kept = []
    for decision in decisions:
        text = str(decision.get("text", ""))
        if decision.get("status") == "rejected":
            continue
        if any(marker and marker in text.lower() for marker in bad):
            continue
        kept.append(decision)
    plan["decisions"] = kept
    return plan


def confirm_thinking_plan(plan: Optional[dict]) -> dict:
    """După confirmarea codului, deciziile planului devin adevăr salvat."""
    plan = dict(plan or {})
    decisions = []
    for decision in plan.get("decisions", []):
        if isinstance(decision, dict) and decision.get("status") != "rejected":
            decisions.append(dict(decision, status="confirmed"))
    plan["decisions"] = decisions
    return plan


# --------------------------------------------------------------------------- #
# G3: efort automat — hard pe fișierele grele, tokeni mult mai mulți
# --------------------------------------------------------------------------- #

_HEAVY_MARKERS = ("mainactivity", "manager", "player", "download", "search",
                  "engine", "wiring", "controller", "game", "render")


def is_heavy_file(rel: str, requirements: str = "",
                  estimated_lines: int = 0) -> bool:
    stem = Path(rel or "").stem.lower()
    if any(marker in stem for marker in _HEAVY_MARKERS):
        return True
    if estimated_lines >= 250:
        return True
    return len(requirements or "") >= 1200


def route_effort(rel: str, requirements: str = "", failures: int = 0,
                 user_effort: Optional[str] = None,
                 user_set_explicitly: bool = False,
                 estimated_lines: int = 0) -> dict:
    """Efortul automat pe tip de sarcină (G3, întărit de Liviu).

    Fișierele grele: gândire HARD + tokeni mult mai mulți, până le
    termină, funcție cu funcție, la toate limbajele. Dacă ceva nu
    iese (eșecuri), fabrica trece singură pe hard și împarte munca.
    Setarea explicită a lui Liviu din panou bate automatul, mereu.
    """
    if user_set_explicitly and user_effort:
        return {"effort": user_effort, "predict_multiplier": 1.0,
                "split": False, "reason": "setarea lui Liviu din panou"}
    heavy = is_heavy_file(rel, requirements, estimated_lines)
    if heavy or failures >= 2:
        return {"effort": "high", "predict_multiplier": 2.5,
                "split": failures >= 2 or heavy,
                "reason": "fișier greu / eșecuri repetate — gândire hard, "
                          "tokeni mult mai mulți, muncă împărțită pe funcții"}
    if failures == 1:
        return {"effort": "medium", "predict_multiplier": 1.5,
                "split": False, "reason": "un eșec — efort ridicat o treaptă"}
    return {"effort": "medium", "predict_multiplier": 1.0,
            "split": False, "reason": "sarcină obișnuită"}


# --------------------------------------------------------------------------- #
# G5: tăierea zgomotului — doar reguli declanșate de fișierul curent
# --------------------------------------------------------------------------- #

_RULE_TRIGGERS: dict[str, tuple[str, ...]] = {
    "runtime_safety": (".kt", ".java", ".py", ".js", ".ts", ".cpp"),
    "honest_download": ("download", "descărc", "descarc"),
    "progress_once": ("progress", "progres", "download"),
    "wire_capabilities": (".kt", ".java", ".py", ".js", ".ts", ".cpp"),
    "reachability": (".kt", ".java", ".js", ".ts"),
    "external_api": ("youtubedl", "yt-dlp", "youtube"),
}


def relevant_rule_names(rel: str, requirements: str = "",
                        all_names: Optional[list[str]] = None) -> list[str]:
    """Doar regulile declanșate de fișierul curent intră în prompt.

    Regulile fără declanșator cunoscut rămân (sunt de bază); cele cu
    declanșator intră doar când fișierul/cerințele le ating. Regulile
    impuse determinist de plase nu se repetă ca text lung.
    """
    haystack = f"{rel} {requirements}".lower()
    out = []
    for name in all_names or []:
        triggers = _RULE_TRIGGERS.get(name)
        if triggers is None or any(t in haystack for t in triggers):
            out.append(name)
    return out


def direct_neighbors(rel: str, neighbors: list[str],
                     requirements: str = "") -> list[str]:
    """Doar vecinii direcți (numiți de cerințe sau de numele fișierului)."""
    req = (requirements or "").lower()
    out = []
    for neighbor in neighbors or []:
        stem = Path(neighbor).stem.lower()
        if stem and stem in req:
            out.append(neighbor)
    return out


# --------------------------------------------------------------------------- #
# G6: micro-contract operațional per funcție
# --------------------------------------------------------------------------- #

def micro_contract(rel: str, requirements: str = "") -> str:
    """Câteva linii: thread, null/gol, lifecycle, stare (engleză)."""
    text = f"{rel} {requirements}".lower()
    lines = ["Operational micro-contract for this file:"]
    if any(k in text for k in ("download", "search", "network", "yt-dlp",
                               "youtubedl", "file", "io")):
        lines.append("- Thread: slow work off the UI thread; publish "
                     "results back on the main thread.")
    else:
        lines.append("- Thread: UI work on the main thread only.")
    lines.append("- Null/empty: empty input shows an empty state, never crashes.")
    if any(k in text for k in ("player", "play", "pause", "engine", "stream")):
        lines.append("- Lifecycle: stop/release the player or engine when "
                     "the screen closes; a new play cancels the old one.")
        lines.append("- State: one state at a time (idle/loading/playing/"
                     "paused/error); every transition updates the UI.")
    if any(k in text for k in ("download", "delete", "library")):
        lines.append("- State: downloaded only after the real file exists; "
                     "delete removes file and library entry together.")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# G7: Gotcha Cards — tipar vechi interzis → tipar nou, doar când relevant
# --------------------------------------------------------------------------- #

GOTCHA_CARDS: list[dict] = [
    {"markers": ("youtubedl", "youtube", "yt-dlp"),
     "card": "Gotcha: NO stringCallback/progressCallback/getInfo() in "
             "youtubedl-android — execute(request, processId, callback) "
             "returns response.out; parse it yourself."},
    {"markers": ("viewbinding", "binding", "include"),
     "card": "Gotcha: ViewBinding without buildFeatures.viewBinding = "
             "true does not compile; every <include> needs an android:id."},
    {"markers": ("object ", "singleton", "manager"),
     "card": "Gotcha: a Kotlin object is a singleton — call it directly, "
             "never construct it with ()."},
    {"markers": ("sharedpreferences", "preferences"),
     "card": "Gotcha: preference keys are exact strings; reuse the "
             "dictionary spelling, never invent a near-miss key."},
    {"markers": ("recyclerview", "adapter"),
     "card": "Gotcha: after changing adapter data, call the notify* "
             "method, or the list on screen stays stale."},
]


def gotcha_cards_for(rel: str, requirements: str = "",
                     code: str = "") -> str:
    haystack = f"{rel} {requirements} {code}".lower()
    cards = [entry["card"] for entry in GOTCHA_CARDS
             if any(marker in haystack for marker in entry["markers"])]
    return "\n".join(cards[:3])


# --------------------------------------------------------------------------- #
# G8: grupare după înrudire, plafon mic (2, rar 3 lipite)
# --------------------------------------------------------------------------- #

_CLUSTERS = (
    ("cautare", ("search", "caut", "filter", "magnifier", "lupa", "query")),
    ("player", ("play", "pause", "resume", "next", "prev", "seek",
                "player", "playlist", "redare")),
    ("descarcare", ("download", "descărc", "descarc")),
    ("taburi", ("tab", "section", "visibility", "naviga", "sectiun")),
    ("biblioteca", ("library", "delete", "remove", "bibliotec", "sterg")),
    ("motor", ("update", "engine", "motor", "actualiz")),
)
_TIGHT_PAIRS = (("play", "pause"), ("open", "close"), ("start", "stop"),
                ("download", "delete"), ("search", "filter"))


def _cluster_of(desc: str) -> Optional[str]:
    low = desc.lower()
    for name, keys in _CLUSTERS:
        if any(key in low for key in keys):
            return name
    return None


def _tightly_linked(descs: list[str]) -> bool:
    joined = " ".join(descs).lower()
    return any(a in joined and b in joined for a, b in _TIGHT_PAIRS)


def group_requirements(reqs: list[dict]) -> list[list[dict]]:
    """Grupare semantică: înrudirea întâi, mărime mică mereu.

    2 cerințe de regulă; 3 doar când a treia e lipită de celelalte
    (producător/consumator, deschidere/închidere gândite împreună).
    """
    groups: list[list[dict]] = []
    by_cluster: dict[str, list[dict]] = {}
    for req in reqs or []:
        desc = str((req or {}).get("desc", ""))
        cluster = _cluster_of(desc)
        if cluster is None:
            groups.append([req])
            continue
        bucket = by_cluster.get(cluster)
        if bucket is not None and len(bucket) >= 2:
            descs = [str(r.get("desc", "")) for r in bucket] + [desc]
            if len(bucket) == 2 and _tightly_linked(descs):
                bucket.append(req)
                by_cluster[cluster] = None  # grupul lipit s-a închis la 3
                continue
            bucket = None
        if bucket is None:
            bucket = []
            by_cluster[cluster] = bucket
            groups.append(bucket)
        bucket.append(req)
    return [g for g in groups if g]


# --------------------------------------------------------------------------- #
# G9+G10: teste proprii, anunțate — nu impuse ca poartă
# --------------------------------------------------------------------------- #

_OWN_TEST_RE = re.compile(r"^\s*OWN_TEST:\s*(.+)$", re.I | re.M)


def parse_own_tests(raw: str) -> list[str]:
    """Testele pe care modelul și le face singur, dacă vrea.

    Liviu: „are școala, dacă vrea își face singur teste, doar să mă
    anunțe" — fabrica le jurnalizează, nu le impune ca poartă.
    """
    return [m.group(1).strip()[:200] for m in _OWN_TEST_RE.finditer(raw or "")][:5]


# --------------------------------------------------------------------------- #
# G11: chei magice și constante partajate în dicționar
# --------------------------------------------------------------------------- #

_MAGIC_KEY_RE = re.compile(
    r"""(?:getString|putString|getInt|putInt|getBoolean|putBoolean|"""
    r"""getStringExtra|putExtra|optString|getString)\s*\(\s*"([^"]{2,60})\"""")
_CONST_RE = re.compile(r"\bconst\s+val\s+([A-Z][A-Z0-9_]*)\s*=\s*\"([^\"]+)\"")


def extract_magic_keys(code: str) -> list[str]:
    """Cheile exacte din cod: preferințe, extra-uri, câmpuri JSON, constante."""
    keys: list[str] = []
    for match in _MAGIC_KEY_RE.finditer(code or ""):
        if match.group(1) not in keys:
            keys.append(match.group(1))
    for match in _CONST_RE.finditer(code or ""):
        entry = f'{match.group(1)}="{match.group(2)}"'
        if entry not in keys:
            keys.append(entry)
    return keys[:40]


def magic_keys_block(keys: list[str]) -> str:
    if not keys:
        return ""
    return ("Magic keys and shared constants — copy the spelling "
            "EXACTLY, character for character:\n"
            + "\n".join(f'- "{key}"' for key in keys[:20]))


def magic_key_problems(code: str, known_keys: list[str]) -> list[str]:
    """Cheia aproape-la-fel (song_path vs songPath) = nepotrivire tăcută."""
    problems = []
    known = {k.lower().replace("_", ""): k for k in known_keys or []}
    for key in extract_magic_keys(code):
        folded = key.lower().replace("_", "")
        original = known.get(folded)
        if original and original != key:
            problems.append(
                f'Magic key "{key}" is a near-miss of the known key '
                f'"{original}" — use the exact spelling from the dictionary.')
    return problems


# --------------------------------------------------------------------------- #
# G12: NEED_FACT — cere fără rușine fapte despre biblioteci externe
# --------------------------------------------------------------------------- #

_NEED_FACT_RE = re.compile(r"^\s*NEED_FACT:\s*([^\n\r`]+)", re.I)


def parse_need_fact(raw: str) -> list[str]:
    out: list[str] = []
    for line in (raw or "").replace("\r\n", "\n").split("\n"):
        if not line.strip():
            continue
        match = _NEED_FACT_RE.match(line)
        if not match:
            break
        request = match.group(1).strip().strip("`'\"")
        if request and request not in out:
            out.append(request)
    return out[:4]


# --------------------------------------------------------------------------- #
# G13: VRAM doar dacă există și cu bifă (regula lui Liviu)
# --------------------------------------------------------------------------- #

#: repeat_penalty neutru la generarea de cod: penalizarea repetiției
#: lovește identificatorii și cuvintele-cheie care trebuie să se repete.
CODE_REPEAT_PENALTY = 1.0


def vram_allowed(checkbox_on: bool, vram_free_gb: Optional[float]) -> bool:
    """Modelul/embeddings trec pe VRAM doar dacă există VRAM liber
    ȘI bifa lui Liviu e pusă. Necunoscut = nu presupune."""
    return bool(checkbox_on) and bool(vram_free_gb) and vram_free_gb > 0.5
