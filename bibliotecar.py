"""bibliotecar.py — bibliotecarul fabricii (PR #37 + #38, designul lui Liviu).

Ideea (Liviu, 2026-12-22): modelul local e un muncitor bun cu atenție
puțină. Nu i se dau 5–8 fișiere întregi (pierde tokeni, pierde context);
i se dă HARTA compactă per fișier — numele fiecărei funcții și, pe scurt,
ce face — ca să știe ce există și să poată cere. Când nu știe o funcție,
cere fără rușine, iar bibliotecarul îi aduce DOAR esențialul: fișa
funcției cerute. Puțin câte puțin: cere o funcție, scrie cod, cere alta,
până termină. Nu contează timpul, ci atenția și performanța.

Bibliotecarul semantic e ChromaDB (cerința lui Liviu: „Neaparat chroma
db!"): ține hărțile per fișier și fișele de funcții indexate, cu
embeddings calculate pe GPU prin Ollama (model mic de embeddings; pe
laptopul lui Liviu cei 4 GB VRAM stau liberi, modelul de cod stă în
RAM). Căutarea e semantică: muncitorul întreabă „cum opresc melodia?",
bibliotecarul aduce fișa lui `togglePlayPause`, chiar dacă muncitorul nu
știa numele. Munca de arhitect (caută, găsește, aduce pe tavă) o face
bibliotecarul, nu modelul de cod.

Degradarea grațioasă e doar plasă de siguranță: dacă ChromaDB lipsește,
embeddings-urile nu răspund sau indexul pică, fabrica NU se oprește —
căutarea deterministă pe fișele text (nume exact + cuvinte-cheie) aduce
același esențial. Drumul principal rămâne ChromaDB; jurnalul spune mereu
care drum a răspuns.

Fișele trăiesc ca text simplu în `.autodev/fise/<cale>.md` (lângă
`.autodev/thinking/` din PR #34): câte un fișier txt per fișier de
proiect, cu numele fiecărei funcții, semnătura reală și o frază scurtă
ce face. Fișa se actualizează după FIECARE funcție acceptată, nu doar
la finalul fișierului.

PR #38 (observația lui Liviu): fișa e registru al adevărului confirmat,
nu jurnal al încercărilor. La fișierele ușoare, scor 1000, totul e curat
din start; la fișierul greu, scor 50/80, în fișă și în index intră doar
ce e corect, confirmat de Gemini / plase / escaladare. Restul rămâne
provizoriu: vizibil în hartă marcat neconfirmat, dar neindexat semantic
ca adevăr — biblioteca nu-l învață greșit. La reparație, muncitorul își
poate cere propria funcție din fișierul curent, verbatim, ca să vadă ce
a scris, în loc să rescrie din memorie.
"""
from __future__ import annotations

import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

# Plafoane de atenție (PR #37): ce intră în prompt din bibliotecă e mic
# și esențial. Excerptul exact (PR #33) își păstrează prioritatea — el
# nu intră în aceste plafoane.
COMPACT_MAP_BUDGET = 2500       # harta compactă (cuprinsul) per sarcină
CARD_ANSWER_BUDGET = 1500       # răspunsul bibliotecarului la o cerere
SEARCH_ANSWER_BUDGET = 1500     # rezultatele unei căutări semantice
SEARCH_TOP_K = 3                # maxim 3 fișe aduse la o căutare
# PR #46: prag de distanță semantică (ChromaDB, spațiu L2 pe vectori
# normalizați: 0 = identic, ~2 = opus). Peste prag, fișa cea mai
# apropiată NU se servește ca adevăr — „nu există fișă" e răspunsul
# cinstit pentru un nume inventat.
SEMANTIC_DISTANCE_MAX = 1.0

# Starea unei funcții în registru (PR #38).
STATUS_CONFIRMED = "confirmată"
STATUS_PROVISIONAL = "provizorie"
STATUS_REJECTED = "respinsă"

FISE_DIRNAME = ".autodev/fise"
CHROMA_DIRNAME = ".autodev/chroma"
CHROMA_COLLECTION = "autodev-biblioteca"

# Modelul de embeddings: mic, rulează pe GPU prin Ollama (VRAM liber).
# Se poate schimba din mediu fără cod: AUTODEV_EMBED_MODEL.
DEFAULT_EMBED_MODEL = "nomic-embed-text"
# PR #42: aceeași adresă ca restul fabricii (config.OLLAMA_URL), care
# ajunge dovedit la Ollama pentru modelul mare. 127.0.0.1 poate rata un
# Ollama legat doar pe IPv6 (::1), unde localhost ajunge.
DEFAULT_OLLAMA_URL = "http://localhost:11434"

# --------------------------------------------------------------------------- #
# Fișa de funcții: nume + semnătură reală + o frază scurtă ce face
# --------------------------------------------------------------------------- #

_SIG_PATTERNS = {
    ".py": re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+[^\n:]+", re.M),
    ".kt": re.compile(
        r"^\s*(?:(?:public|private|internal|protected|data|sealed|open|abstract|override|suspend)\s+)*"
        r"(?:class|interface|object|enum\s+class|fun|val|var)\s+[^\n{=]+", re.M),
    ".java": re.compile(
        r"^\s*(?:(?:public|private|protected|data|sealed|open|abstract|override|suspend|static|final)\s+)*"
        r"(?:class|interface|object|enum\s+class|fun|val|var)\s+[^\n{=]+", re.M),
    ".cpp": re.compile(r"^\s*(?:class|struct|enum)\s+\w+[^\n{;]*|^\s*[\w:<>\*&]+\s+\w+\s*\([^;{]*\)\s*[{;]", re.M),
    ".js": re.compile(
        r"^\s*(?:export\s+)?(?:async\s+)?(?:function\s+\w+\s*\([^)]*\)|class\s+\w+|const\s+\w+\s*=\s*(?:async\s*)?\([^)]*\)\s*=>)", re.M),
}
_SIG_PATTERNS[".kts"] = _SIG_PATTERNS[".kt"]
for _suf in (".cc", ".cxx", ".h", ".hpp"):
    _SIG_PATTERNS[_suf] = _SIG_PATTERNS[".cpp"]
for _suf in (".ts", ".jsx", ".tsx"):
    _SIG_PATTERNS[_suf] = _SIG_PATTERNS[".js"]

_NAME_RE = re.compile(
    r"\b(?:fun|def|class|interface|object|function|struct|enum(?:\s+class)?|val|var|const)\s+([A-Za-z_]\w*)")
_CPP_NAME_RE = re.compile(r"^\s*[\w:<>\*&]+\s+(\w+)\s*\(")

# Descrierea scurtă derivată din nume, în ENGLEZĂ (PR #39: modelele sunt
# antrenate pe engleză; jurnalul pentru Liviu rămâne românesc). Descrierea
# nu inventează dincolo de cod: e numele, spus ca frază.
_VERB_EN = {
    "play": "plays", "pause": "pauses playback", "toggle": "toggles",
    "resume": "resumes", "stop": "stops", "seek": "moves the playback position",
    "next": "next", "previous": "previous", "prev": "previous",
    "rewind": "rewinds", "forward": "forwards",
    "download": "downloads", "search": "searches", "filter": "filters",
    "delete": "deletes", "remove": "removes", "add": "adds",
    "get": "returns", "set": "sets", "load": "loads", "save": "saves",
    "update": "updates", "init": "initializes", "extract": "extracts",
    "create": "creates", "build": "builds", "check": "checks",
    "show": "shows", "hide": "hides", "open": "opens", "close": "closes",
    "start": "starts", "refresh": "refreshes", "persist": "persists",
    "parse": "parses", "format": "formats", "handle": "handles",
    "setup": "sets up", "wire": "wires", "bind": "binds",
    "duration": "the duration", "progress": "the progress",
    "playlist": "the playlist", "song": "the song", "songs": "the songs",
    "library": "the library", "engine": "the engine",
    "stream": "the audio stream", "url": "the URL", "file": "the file",
    "state": "the state", "listener": "the listener",
    "change": "the change", "current": "current", "all": "all",
}
_VERB_RO = _VERB_EN  # alias istoric


def _name_words(name: str) -> list[str]:
    """togglePlayPause -> [toggle, play, pause]; get_library_songs -> [...]."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name or "")
    spaced = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", spaced)
    return [w.lower() for w in re.split(r"[_\s]+", spaced) if w]


def _summary_from_name(name: str) -> str:
    """Frază scurtă derivată determinist din numele funcției.

    Traduce cuvintele cunoscute; cele necunoscute rămân ca atare. Nu
    inventează comportament: e numele, spus pe românește.
    """
    words = _name_words(name)
    if not words:
        return ""
    if words[0] == "toggle" and len(words) > 1:
        rest = " ".join(words[1:])
        return f"Toggles {rest} (start/stop)"
    parts = [_VERB_EN.get(w, w) for w in words]
    text = " ".join(parts)
    return text[:1].upper() + text[1:]


def _doc_summary(lines: list[str], idx: int) -> str:
    """Descrierea din comentariul/docstring-ul de deasupra funcției, dacă există."""
    j = idx - 1
    found: list[str] = []
    while j >= 0 and len(found) < 3:
        stripped = lines[j].strip()
        if stripped.startswith(("//", "#")) and not stripped.startswith(("#!", "#include")):
            text = stripped.lstrip("/# ").strip()
            if text and not text.startswith(("TODO", "FIXME")):
                found.append(text)
            j -= 1
            continue
        if stripped.startswith(("*", "/*")):
            text = stripped.strip("/* ").strip()
            if text:
                found.append(text)
            j -= 1
            continue
        break
    if found:
        return " ".join(reversed(found))[:160]
    # Docstring Python imediat sub definiție.
    if idx + 1 < len(lines):
        nxt = lines[idx + 1].strip()
        m = re.match(r'"""(.+?)(?:"""|$)', nxt) or re.match(r"'''(.+?)(?:'''|$)", nxt)
        if m and m.group(1).strip():
            return m.group(1).strip()[:160]
    return ""


def function_cards(rel: str, code: str, requirements: str = "") -> list[dict]:
    """Fișele funcțiilor unui fișier: {name, signature, summary, file}.

    Semnăturile sunt cele reale din cod (complete, PR #36). Descrierea
    scurtă vine, în ordine: comentariul/docstring-ul de lângă funcție,
    cerința care numește funcția, numele tradus. Niciodată inventată
    dincolo de cod. Proprietățile simple (val/var fără funcție) intră
    doar dacă sunt publice — harta e pentru ce poate chema un vecin.
    """
    suffix = Path(rel).suffix.lower()
    pattern = _SIG_PATTERNS.get(suffix)
    if pattern is None or not (code or "").strip():
        return []
    lines = code.splitlines()
    req_lines = [ln.strip() for ln in (requirements or "").splitlines() if ln.strip()]
    cards: list[dict] = []
    seen: set[str] = set()
    for match in pattern.finditer(code):
        signature = " ".join(match.group(0).split())
        name_match = _NAME_RE.search(signature) or _CPP_NAME_RE.match(signature)
        if not name_match:
            continue
        name = name_match.group(1)
        if name in seen:
            continue
        seen.add(name)
        line_idx = code[:match.start()].count("\n")
        summary = _doc_summary(lines, line_idx)
        if not summary:
            for req in req_lines:
                if re.search(rf"\b{re.escape(name)}\b", req):
                    summary = re.sub(r"^R\d+\s*[:.\-]\s*", "", req)[:160]
                    break
        if not summary:
            summary = _summary_from_name(name)
        cards.append({
            "name": name,
            "signature": signature,
            "summary": summary,
            "file": rel,
            "private": bool(re.search(r"\bprivate\b", signature)),
            "status": STATUS_PROVISIONAL,
            "source": "",
        })
    return cards


def render_file_card(rel: str, cards: list[dict]) -> str:
    """Fișa text a unui fișier (harta lui): nume, semnătură, ce face pe scurt."""
    out = [f"# Function cards — {rel}", ""]
    if not cards:
        out.append("(no public functions yet)")
    for card in cards:
        out.append(f"## {card['name']}")
        out.append(f"- signature: `{card['signature']}`")
        if card.get("summary"):
            out.append(f"- what it does: {card['summary']}")
        status = card.get("status") or STATUS_PROVISIONAL
        source = f" ({card['source']})" if card.get("source") else ""
        status_en = {"confirmată": "confirmed", "provizorie": "provisional", "respinsă": "rejected"}.get(status, status)
        out.append(f"- status: {status_en}{source}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def parse_file_card(text: str, rel: str = "") -> list[dict]:
    """Recitește fișele dintr-o fișă text salvată (drumul fără ChromaDB)."""
    cards: list[dict] = []
    current: Optional[dict] = None
    for line in (text or "").splitlines():
        if line.startswith("## "):
            current = {"name": line[3:].strip(), "signature": "", "summary": "",
                       "file": rel, "private": False,
                       "status": STATUS_PROVISIONAL, "source": ""}
            cards.append(current)
        elif current is not None and line.startswith(("- semnătură:", "- signature:")):
            current["signature"] = line.split(":", 1)[1].strip().strip("`")
            current["private"] = bool(re.search(r"\bprivate\b", current["signature"]))
        elif current is not None and line.startswith(("- ce face:", "- what it does:")):
            current["summary"] = line.split(":", 1)[1].strip()
        elif current is not None and line.startswith(("- stare:", "- status:")):
            raw = line.split(":", 1)[1].strip()
            m = re.match(r"(confirmată|provizorie|respinsă|confirmed|provisional|rejected)\s*(?:\(([^)]*)\))?", raw)
            if m:
                current["status"] = {"confirmed": STATUS_CONFIRMED, "provisional": STATUS_PROVISIONAL, "rejected": STATUS_REJECTED}.get(m.group(1), m.group(1))
                current["source"] = (m.group(2) or "").strip()
    return [c for c in cards if c["name"]]


def compact_map(cards_by_file: dict[str, list[dict]],
                budget: int = COMPACT_MAP_BUDGET) -> str:
    """Harta compactă (cuprinsul) pentru prompt: nume + fraza scurtă, per fișier.

    NU fișele întregi, NU semnăturile complete — alea se cer bibliotecarului
    pe nume. Plafon strict: fișierele care nu încap sunt numite, nu tăiate
    la mijlocul unei funcții.
    """
    parts: list[str] = []
    used = 0
    omitted: list[str] = []
    for rel in sorted(cards_by_file):
        cards = [c for c in cards_by_file[rel] if not c.get("private") and c.get("status") != STATUS_REJECTED]
        if not cards:
            continue
        block_lines = [f"{rel}:"]
        for card in cards:
            summary = (card.get("summary") or "").strip()
            mark = " (unconfirmed)" if card.get("status") != STATUS_CONFIRMED else ""
            block_lines.append(f"  {card['name']}{mark}" + (f" — {summary}" if summary else ""))
        block = "\n".join(block_lines)
        if used + len(block) > budget:
            omitted.append(rel)
            continue
        parts.append(block)
        used += len(block) + 1
    if omitted:
        parts.append(
            f"({len(omitted)} file(s) omitted from the map for budget — "
            f"ask for a function card by name: NEED_FUNC: <name>; omitted: {', '.join(omitted[:8])})")
    if not parts:
        return ""
    return ("[compact map — neighbor functions and briefly what they do; "
            "ask for the exact signature with NEED_FUNC: <name>]\n" + "\n".join(parts))


def render_card_answer(card: dict, budget: int = CARD_ANSWER_BUDGET) -> str:
    """Răspunsul bibliotecarului: doar fișa cerută, esențialul."""
    lines = [f"[function card {card['name']} from {card['file']}]",
             f"signature: {card['signature']}"]
    if card.get("summary"):
        lines.append(f"what it does: {card['summary']}")
    if card.get("status") and card["status"] != STATUS_CONFIRMED:
        lines.append("status: provisional — not confirmed yet, not library truth")
    return "\n".join(lines)[:budget]


# --------------------------------------------------------------------------- #
# Căutarea deterministă (plasa de siguranță fără ChromaDB)
# --------------------------------------------------------------------------- #

def _fold(text: str) -> str:
    """Minuscule fără diacritice, pentru potrivire pe cuvinte-cheie."""
    decomposed = unicodedata.normalize("NFKD", (text or "").lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


_STOPWORDS = {"cum", "care", "unde", "cand", "când", "pentru", "vreau",
              "the", "how", "what", "where", "when", "with", "from",
              "does", "can", "this", "that", "into", "your"}


def _tokens(text: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", _fold(text))
            if len(t) >= 3 and t not in _STOPWORDS]


def _token_match(a: str, b: str) -> bool:
    """Potrivire tolerantă RO: prefix comun de cel puțin 4 litere (opresc/oprește)."""
    if a == b:
        return True
    common = 0
    for ca, cb in zip(a, b):
        if ca != cb:
            break
        common += 1
    return common >= 4


# Întrebarea poate veni în română („cum opresc melodia?"), fișele sunt în
# engleză (PR #39): sinonimele traduc intenția, nu ghicesc funcția.
_QUERY_SYNONYMS = {
    "opresc": ("pause", "stop", "toggle"), "opreste": ("pause", "stop"),
    "melodia": ("song", "play"), "melodie": ("song",),
    "caut": ("search",), "cauta": ("search",),
    "descarc": ("download",), "descarca": ("download",),
    "sterg": ("delete", "remove"), "urmatoarea": ("next",),
    "anterioara": ("previous",), "biblioteca": ("library",),
}


def deterministic_search(cards: list[dict], query: str,
                         limit: int = SEARCH_TOP_K) -> list[dict]:
    """Căutare pe nume exact + cuvinte-cheie din nume/descriere/semnătură."""
    query = (query or "").strip()
    if not query:
        return []
    cards = [c for c in cards if c.get("status") == STATUS_CONFIRMED]
    exact = [c for c in cards if c["name"].lower() == query.lower()]
    if exact:
        return exact[:limit]
    q_tokens = _tokens(query)
    q_tokens = q_tokens + [syn for tok in list(q_tokens)
                           for syn in _QUERY_SYNONYMS.get(tok, ())]
    if not q_tokens:
        return []
    scored: list[tuple[int, dict]] = []
    for card in cards:
        hay = _tokens(f"{card['name']} {' '.join(_name_words(card['name']))} "
                       f"{card.get('summary', '')} {card.get('signature', '')}")
        score = 0
        for qt in q_tokens:
            # Fiecare potrivire contează; potrivirea exactă bate prefixul.
            score += sum(2 if qt == ht else 1 for ht in hay
                         if _token_match(qt, ht))
        if score:
            scored.append((score, card))
    scored.sort(key=lambda item: (-item[0], item[1]["name"]))
    return [card for _score, card in scored[:limit]]


# --------------------------------------------------------------------------- #
# Bibliotecarul: ChromaDB pe GPU (drumul principal) + plasă deterministă
# --------------------------------------------------------------------------- #

class Librarian:
    """Biblioteca proiectului: hărți per fișier + fișe de funcții indexate.

    Drumul principal e ChromaDB cu embeddings Ollama pe GPU: indexarea se
    face la fiecare actualizare de fișă, căutarea e semantică și aduce
    doar esențialul (top puține fișe, plafonate). Orice eșec (ChromaDB
    neinstalat, Ollama/embeddings indisponibil, index corupt) degradează
    grațios la căutarea deterministă pe fișele text — fabrica nu se
    oprește niciodată din cauza bibliotecarului. `last_backend` spune
    care drum a răspuns ultima dată ("chromadb" sau "determinist"), ca
    jurnalul să fie cinstit.
    """

    def __init__(self, project_dir: str,
                 ollama_url: Optional[str] = None,
                 embed_model: Optional[str] = None,
                 use_chroma: Optional[bool] = None,
                 global_dir: Optional[str] = None) -> None:
        self.project_dir = Path(project_dir)
        self.ollama_url = (ollama_url or os.environ.get("AUTODEV_OLLAMA_URL")
                           or DEFAULT_OLLAMA_URL).rstrip("/")
        self.embed_model = (embed_model or os.environ.get("AUTODEV_EMBED_MODEL")
                            or DEFAULT_EMBED_MODEL)
        if use_chroma is None:
            use_chroma = os.environ.get("AUTODEV_LIBRARIAN_CHROMA", "1") != "0"
        self.use_chroma = use_chroma
        self._cards: dict[str, list[dict]] = {}
        self._indexed_ids: dict[str, set[str]] = {}
        self.working_file: str = ""
        self.last_confirmed: list[str] = []
        self.last_provisional: list[str] = []
        self._collection = None
        self._global_collection = None
        # PR #39: biblioteca între proiecte — fișele confirmate din toate
        # proiectele lui Liviu, căutate semantic la sarcini noi. Rezultatele
        # din alte proiecte sunt exemple, nu adevăr al proiectului curent.
        self.global_dir = Path(
            global_dir or os.environ.get("AUTODEV_GLOBAL_LIBRARY")
            or (Path.home() / ".autodev" / "biblioteca-globala"))
        self._chroma_failed = False
        self.last_backend = "determinist"
        # PR #41: starea de sănătate pentru bulina verde din interfață.
        self._health_cache: Optional[dict] = None
        self._health_at: float = 0.0
        # PR #42: motivul exact al ultimului eșec de embeddings, pentru
        # jurnal — „embeddings nu răspunde" fără cauză nu ajută pe nimeni.
        self.last_embed_error: str = ""

    # -- fișe pe disc ---------------------------------------------------- #
    def card_path(self, rel: str) -> Path:
        return self.project_dir / FISE_DIRNAME / f"{rel}.md"

    def set_working_file(self, rel: str) -> None:
        """Fișierul curent în lucru: NEED_FUNC îi poate cere propria funcție."""
        self.working_file = rel or ""

    def _existing_cards(self, rel: str) -> list[dict]:
        if rel in self._cards:
            return self._cards[rel]
        card_file = self.card_path(rel)
        try:
            if card_file.is_file():
                return parse_file_card(
                    card_file.read_text(encoding="utf-8", errors="replace"), rel)
        except OSError:
            pass
        return []

    def _write_card_file(self, rel: str, cards: list[dict]) -> None:
        try:
            path = self.card_path(rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(render_file_card(rel, cards), encoding="utf-8")
        except OSError:
            pass  # fișa e ajutor, nu condiție: fabrica nu pică pentru ea

    def update_file(self, rel: str, code: str, requirements: str = "",
                    confirmed: bool = False, source: str = "",
                    score: Optional[int] = None) -> list[dict]:
        """Actualizează registrul fișierului (PR #38: doar ce e corect).

        `confirmed=True` doar la confirmare reală: verdict OK de la
        Gemini, plase locale trecute + cerință verificată local, sau
        reparație acceptată după escaladare. Funcțiile unei versiuni
        REFA (scor 50/80/90) rămân provizorii: vizibile în hartă marcate
        neconfirmate, dar neindexate semantic ca adevăr. O funcție
        confirmată anterior, stricată de o încercare nouă, rămâne în
        registru în versiunea confirmată (cea mai bună versiune câștigă).
        """
        extracted = function_cards(rel, code, requirements)
        existing = {c["name"]: c for c in self._existing_cards(rel)}
        merged: list[dict] = []
        for card in extracted:
            old = existing.get(card["name"])
            if confirmed:
                card = dict(card, status=STATUS_CONFIRMED,
                            source=source or "verificare")
            elif old is not None and old.get("status") == STATUS_CONFIRMED:
                card = old  # versiunea confirmată câștigă peste încercarea nouă
            elif (old is not None and old.get("status") == STATUS_REJECTED
                    and old.get("signature") == card.get("signature")):
                card = old  # respinsă și neschimbată: nu reînvie ca adevăr
            else:
                card = dict(card, status=STATUS_PROVISIONAL, source="")
            merged.append(card)
        if not confirmed:
            # Funcțiile confirmate dispărute/stricate în încercarea nouă
            # rămân în registru: încercarea nu șterge adevărul confirmat.
            present = {c["name"] for c in merged}
            for name, old in existing.items():
                if name not in present and old.get("status") == STATUS_CONFIRMED:
                    merged.append(old)
        self._cards[rel] = merged
        self.last_confirmed = [c["name"] for c in merged
                               if c.get("status") == STATUS_CONFIRMED]
        self.last_provisional = [c["name"] for c in merged
                                 if c.get("status") == STATUS_PROVISIONAL]
        self._write_card_file(rel, merged)
        self._index_cards(rel, merged)
        return merged

    def confirm_file(self, rel: str, code: str, source: str,
                     requirements: str = "") -> list[dict]:
        """Confirmă funcțiile fișierului (Gemini / plase / escaladare)."""
        return self.update_file(rel, code, requirements,
                                confirmed=True, source=source)

    def reject(self, rel: str, names: list[str]) -> list[str]:
        """Scoate funcții contrazise din adevărul bibliotecii (igienă).

        Intrarea din ChromaDB se șterge, fișa le marchează respinse —
        biblioteca nu-l mai învață greșit pe muncitor.
        """
        wanted = {n.lower() for n in names or []}
        if not wanted:
            return []
        cards = self._existing_cards(rel)
        rejected: list[str] = []
        for card in cards:
            if card["name"].lower() in wanted and card.get("status") != STATUS_REJECTED:
                card["status"] = STATUS_REJECTED
                card["source"] = ""
                rejected.append(card["name"])
        if rejected:
            self._cards[rel] = cards
            self._write_card_file(rel, cards)
            self._index_cards(rel, cards)
        return rejected

    def reject_contradicted(self, rel: str, notes: str) -> list[str]:
        """Respinge funcțiile numite de review ca inexistente/inventate.

        Precis pe nume: doar tipare clare („X does not exist", „Do NOT
        call X", „X() invented") — o mențiune obișnuită într-un fix nu
        scoate o funcție confirmată din bibliotecă.
        """
        names: list[str] = []
        for card in self._existing_cards(rel):
            name = re.escape(card["name"])
            patterns = [
                rf"(?:\w+\.)?{name}(?:\(\))?\s+(?:does not exist|este inexistent|inexistent|invented|inventat)\b",
                rf"\b(?:do not call|nu chema)\s+(?:\w+\.)?{name}\b",
                rf"\b(?:invented|inventat)\s+(?:method\s+|metoda\s+)?(?:\w+\.)?{name}\b",
            ]
            if any(re.search(pat, notes or "", re.I) for pat in patterns):
                names.append(card["name"])
        return self.reject(rel, names)

    def ensure_cards(self, files: list[str]) -> None:
        """Generează fișele lipsă din codul de pe disc (proiect existent).

        Codul existent fără confirmare intră provizoriu: harta îl arată
        marcat neconfirmat, indexul semantic nu-l tratează ca adevăr.
        """
        for rel in files or []:
            if rel in self._cards:
                continue
            path = self.project_dir / rel
            card_file = self.card_path(rel)
            try:
                if card_file.is_file():
                    self._cards[rel] = parse_file_card(
                        card_file.read_text(encoding="utf-8", errors="replace"), rel)
                    self._index_cards(rel, self._cards[rel])
                elif path.is_file():
                    self.update_file(rel, path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue

    def cards_for(self, rel: str) -> list[dict]:
        if rel not in self._cards:
            self.ensure_cards([rel])
        return self._cards.get(rel, [])

    def all_cards(self) -> list[dict]:
        return [card for cards in self._cards.values() for card in cards]

    def compact_map_for(self, rels: list[str],
                        budget: int = COMPACT_MAP_BUDGET) -> str:
        self.ensure_cards(rels)
        return compact_map({rel: self._cards.get(rel, []) for rel in rels}, budget)

    # -- ChromaDB (drumul principal) ------------------------------------- #
    def _embed_options(self) -> dict:
        # PR #40 (regula lui Liviu): embeddings pe VRAM doar dacă există
        # și bifa USE_VRAM e pusă; altfel pe CPU (num_gpu=0).
        if os.environ.get("USE_VRAM", "1").strip().lower() not in ("1", "true", "yes"):
            return {"options": {"num_gpu": 0}}
        return {}

    def _embed_post(self, path: str, payload: dict, timeout: float) -> Optional[dict]:
        """POST la Ollama; None la eșec, cu motivul exact în last_embed_error."""
        request = urllib.request.Request(
            f"{self.ollama_url}{path}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace").strip()[:120]
            except Exception:
                pass
            self.last_embed_error = (
                f"HTTP {exc.code} la {path}" + (f": {detail}" if detail else ""))
        except (TimeoutError, urllib.error.URLError) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
                self.last_embed_error = (
                    f"timeout după {timeout:g}s la {path} "
                    f"(modelul de embeddings se încarcă?)")
            else:
                self.last_embed_error = f"nu ajung la {self.ollama_url}{path}: {reason}"
        except Exception as exc:  # noqa: BLE001 — motivul ajunge în jurnal
            self.last_embed_error = f"{type(exc).__name__} la {path}: {exc}"
        return None

    def _embed(self, texts: list[str], timeout: float = 30) -> Optional[list[list[float]]]:
        """Embeddings prin Ollama (model mic, pe GPU). None la orice eșec.

        PR #42: ruta curentă /api/embed (input listă, embeddings listă de
        vectori normalizați) — aceeași pe care Liviu a dovedit-o cu curl
        pe 2026-12-23, când fabrica spunea „embeddings nu răspunde"
        cerând pe ruta veche /api/embeddings și înghițind excepția.
        Ruta veche rămâne plasă doar pentru Ollama vechi (404/405).
        """
        if not texts:
            return []
        payload = {"model": self.embed_model, "input": list(texts),
                   **self._embed_options()}
        data = self._embed_post("/api/embed", payload, timeout)
        if data is not None:
            vectors = data.get("embeddings")
            if (isinstance(vectors, list) and len(vectors) == len(texts)
                    and all(isinstance(v, list) and v for v in vectors)):
                self.last_embed_error = ""
                return [[float(x) for x in v] for v in vectors]
            self.last_embed_error = "răspuns /api/embed fără embeddings valide"
            return None
        if not self.last_embed_error.startswith(("HTTP 404", "HTTP 405")):
            return None
        # Ollama vechi, fără /api/embed: ruta veche, câte un text.
        vectors = []
        for text in texts:
            old_payload = {"model": self.embed_model, "prompt": text,
                           **self._embed_options()}
            old = self._embed_post("/api/embeddings", old_payload, timeout)
            vector = (old or {}).get("embedding")
            if not isinstance(vector, list) or not vector:
                if old is not None:
                    self.last_embed_error = (
                        "răspuns /api/embeddings fără embedding valid")
                return None
            vectors.append([float(x) for x in vector])
        self.last_embed_error = ""
        return vectors

    def _embed_probe(self) -> Optional[list[list[float]]]:
        """Proba de sănătate (PR #42): timeout realist + o reîncercare.

        Prima încărcare a modelului de embeddings (274 MB, pe GPU, lângă
        modelul mare rezident) poate depăși vechiul timeout de 5 s, deși
        Ollama și modelul merg — curl-ul lui Liviu a răspuns imediat
        după. 30 s + o reîncercare acoperă încărcarea; proba rulează în
        fir de fundal, interfața nu așteaptă.
        """
        vectors = self._embed(["autodev health check"], timeout=30)
        if vectors is None:
            vectors = self._embed(["autodev health check"], timeout=30)
        return vectors

    def health(self, force: bool = False, ttl: float = 60.0) -> dict:
        """Starea reală a bibliotecarului, pentru bulina verde (PR #41).

        Cerința lui Liviu (2026-12-23): „trebuia facut pe aplicatie o
        bulina, care se face verde daca aplicatia vede chroma db, ca sa
        fim siguri". Verde doar când ChromaDB e instalat ȘI modelul de
        embeddings răspunde la o probă reală — nu doar import reușit.
        Altfel gri, cu motivul scurt în română. Rezultatul se cache-uiește
        `ttl` secunde, ca verificarea periodică să nu blocheze fluxul.
        """
        now = time.monotonic()
        if (not force and self._health_cache is not None
                and now - self._health_at < ttl):
            return dict(self._health_cache)
        result = {"active": False, "backend": "determinist",
                  "reason": "", "embed_model": self.embed_model}
        if not self.use_chroma:
            result["reason"] = "ChromaDB dezactivat"
        else:
            try:
                import chromadb  # noqa: F401
            except Exception:
                result["reason"] = "chromadb neinstalat"
            else:
                if self._chroma_collection() is None:
                    result["reason"] = "indexul ChromaDB nu se deschide"
                elif self._embed_probe() is None:
                    # PR #42: motivul exact, nu doar „nu răspunde".
                    detail = self.last_embed_error or "cauză necunoscută"
                    result["reason"] = f"embeddings nu răspunde: {detail}"
                else:
                    result.update(active=True, backend="chromadb", reason="")
        self.last_backend = result["backend"]
        self._health_cache = dict(result)
        self._health_at = now
        return result

    def _chroma_collection(self):
        """Colecția ChromaDB persistentă, creată la nevoie. None = plasă deterministă."""
        if not self.use_chroma or self._chroma_failed:
            return None
        if self._collection is not None:
            return self._collection
        try:
            import chromadb  # dependență principală a bibliotecarului (PR #37)
            client = chromadb.PersistentClient(
                path=str(self.project_dir / CHROMA_DIRNAME))
            self._collection = client.get_or_create_collection(
                CHROMA_COLLECTION, metadata={"hnsw:space": "cosine"})
        except Exception:
            self._chroma_failed = True
            return None
        return self._collection

    @staticmethod
    def _card_text(card: dict) -> str:
        return (f"{card['name']} ({card['file']}): {card.get('summary', '')} "
                f"Signature: {card['signature']}")

    def _index_cards(self, rel: str, cards: list[dict]) -> None:
        """Sincronizează indexul cu adevărul confirmat al fișierului.

        Doar funcțiile confirmate se indexează. Intrările provizorii,
        respinse sau dispărute se șterg din ChromaDB (fără dubluri, fără
        greșeli învățate) — aceeași igienă ca planul de gândire (PR #34).
        """
        confirmed = [c for c in cards if c.get("status") == STATUS_CONFIRMED]
        # PR #39: confirmatul intră în biblioteca între proiecte chiar și
        # fără ChromaDB (registrul determinist), ca exemplele să existe.
        self._index_global(rel, confirmed)
        collection = self._chroma_collection()
        if collection is None:
            return
        wanted_ids = {f"{rel}::{c['name']}" for c in confirmed}
        stale_ids = {f"{rel}::{c['name']}" for c in cards} - wanted_ids
        stale_ids |= self._indexed_ids.get(rel, set()) - wanted_ids
        if stale_ids and hasattr(collection, "delete"):
            try:
                collection.delete(ids=sorted(stale_ids))
            except Exception:
                self._chroma_failed = True
                return
        self._indexed_ids[rel] = set(wanted_ids)
        if not confirmed:
            return
        texts = [self._card_text(card) for card in confirmed]
        vectors = self._embed(texts)
        if vectors is None:
            self._chroma_failed = True
            return
        try:
            collection.upsert(
                ids=[f"{rel}::{card['name']}" for card in confirmed],
                embeddings=vectors,
                documents=texts,
                metadatas=[{"file": rel, "name": card["name"],
                            "signature": card["signature"],
                            "summary": card.get("summary", ""),
                            "status": STATUS_CONFIRMED,
                            "source": card.get("source", "")} for card in confirmed],
            )
        except Exception:
            self._chroma_failed = True

    # -- biblioteca între proiecte (PR #39) ------------------------------ #
    def _global_chroma(self):
        if not self.use_chroma or self._chroma_failed:
            return None
        if self._global_collection is not None:
            return self._global_collection
        try:
            import chromadb
            client = chromadb.PersistentClient(path=str(self.global_dir / "chroma"))
            self._global_collection = client.get_or_create_collection(
                "autodev-globala", metadata={"hnsw:space": "cosine"})
        except Exception:
            return None
        return self._global_collection

    def _global_cards_path(self) -> Path:
        return self.global_dir / "fise-confirmate.json"

    def _index_global(self, rel: str, confirmed: list[dict]) -> None:
        """Doar fișele confirmate intră în colecția globală (PR #38+#39)."""
        confirmed = [c for c in confirmed
                     if c.get("status") == STATUS_CONFIRMED]
        if not confirmed:
            return
        project = self.project_dir.name
        # Plasa deterministă: registru JSON al fișelor confirmate globale.
        try:
            path = self._global_cards_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            registry = {}
            if path.is_file():
                registry = json.loads(path.read_text(encoding="utf-8"))
            for card in confirmed:
                registry[f"{project}::{rel}::{card['name']}"] = {
                    "name": card["name"], "signature": card["signature"],
                    "summary": card.get("summary", ""), "file": rel,
                    "project": project, "status": STATUS_CONFIRMED,
                    "source": card.get("source", "")}
            path.write_text(json.dumps(registry, ensure_ascii=False),
                            encoding="utf-8")
        except (OSError, ValueError):
            pass
        collection = self._global_chroma()
        if collection is None:
            return
        texts = [self._card_text(c) for c in confirmed]
        vectors = self._embed(texts)
        if vectors is None:
            return
        try:
            collection.upsert(
                ids=[f"{project}::{rel}::{c['name']}" for c in confirmed],
                embeddings=vectors, documents=texts,
                metadatas=[{"file": rel, "name": c["name"],
                            "signature": c["signature"],
                            "summary": c.get("summary", ""),
                            "project": project,
                            "status": STATUS_CONFIRMED,
                            "source": c.get("source", "")}
                           for c in confirmed])
        except Exception:
            pass

    def search_global(self, query: str,
                      limit: int = SEARCH_TOP_K) -> list[dict]:
        """Căutare semantică în biblioteca între proiecte.

        Rezultatele poartă `project` și sunt exemple din alte proiecte,
        nu adevăr al proiectului curent. Fără ChromaDB, căutarea
        deterministă pe registrul JSON aduce același esențial.
        """
        collection = self._global_chroma()
        if collection is not None:
            vectors = self._embed([query])
            if vectors is not None:
                try:
                    result = collection.query(
                        query_embeddings=vectors, n_results=max(1, limit))
                    metadatas = (result.get("metadatas") or [[]])[0]
                    distances = (result.get("distances") or [[]])[0]
                    cards = [{
                        "name": str(m.get("name", "")),
                        "signature": str(m.get("signature", "")),
                        "summary": str(m.get("summary", "")),
                        "file": str(m.get("file", "")),
                        "project": str(m.get("project", "")),
                        "private": False, "status": STATUS_CONFIRMED,
                        "source": str(m.get("source", "")),
                    } for m in metadatas if m and m.get("name")]
                    if cards:
                        self.last_backend = "chromadb"
                        return cards[:limit]
                except Exception:
                    pass
        try:
            registry = json.loads(
                self._global_cards_path().read_text(encoding="utf-8"))
            cards = list(registry.values())
        except (OSError, ValueError):
            cards = []
        self.last_backend = "determinist"
        return deterministic_search(cards, query, limit)

    def index_text(self, doc_id: str, text: str, kind: str = "nota") -> None:
        """Indexează un text liber (plan de gândire, eroare + reparație)."""
        collection = self._chroma_collection()
        if collection is None or not (text or "").strip():
            return
        vectors = self._embed([text])
        if vectors is None:
            self._chroma_failed = True
            return
        try:
            collection.upsert(ids=[doc_id], embeddings=vectors,
                              documents=[text[:4000]],
                              metadatas=[{"file": "", "name": doc_id,
                                          "signature": "", "summary": kind}])
        except Exception:
            self._chroma_failed = True

    # -- căutare: doar esențialul ---------------------------------------- #
    def search(self, query: str, limit: int = SEARCH_TOP_K) -> list[dict]:
        """Căutare semantică în ChromaDB; plasă deterministă la eșec.

        Întoarce cel mult `limit` fișe — esențialul pentru cerința
        curentă, niciodată fișiere întregi.
        """
        collection = self._chroma_collection()
        if collection is not None:
            vectors = self._embed([query])
            if vectors is not None:
                try:
                    result = collection.query(
                        query_embeddings=vectors, n_results=max(1, limit))
                    metadatas = (result.get("metadatas") or [[]])[0]
                    distances = (result.get("distances") or [[]])[0]
                    cards = [{
                        "name": str(meta.get("name", "")),
                        "signature": str(meta.get("signature", "")),
                        "summary": str(meta.get("summary", "")),
                        "file": str(meta.get("file", "")),
                        "private": False,
                        "status": STATUS_CONFIRMED,
                        "source": str(meta.get("source", "")),
                    } for meta, dist in zip(metadatas,
                                            distances + [0.0] * len(metadatas))
                        if meta and meta.get("name")
                        and meta.get("status") == STATUS_CONFIRMED
                        and (dist is None or dist <= SEMANTIC_DISTANCE_MAX)]
                    if cards:
                        self.last_backend = "chromadb"
                        return cards[:limit]
                except Exception:
                    self._chroma_failed = True
            else:
                self._chroma_failed = True
        self.last_backend = "determinist"
        return deterministic_search(self.all_cards(), query, limit)

    def card_for(self, name: str, owner: str = "") -> Optional[dict]:
        """Fișa unei funcții cerute pe nume (exact, apoi semantic).

        PR #46: proprietarul e respectat (două clase cu aceeași metodă
        nu se amestecă), iar fișa provizorie nu se servește ca adevăr
        pe nume exact — regula fișei-adevăr (PR #38) ține pe toate
        drumurile, nu doar în indexul semantic.
        """
        name = (name or "").strip()
        if not name:
            return None
        exact = [c for c in self.all_cards()
                 if c["name"].lower() == name.lower()]
        if owner:
            owned = [c for c in exact
                     if Path(c.get("file", "")).stem.lower() == owner.lower()]
            if owned:
                exact = owned
            elif exact:
                return None  # există, dar la alt proprietar — nu ghicim
        for card in exact:
            if card.get("status") == STATUS_REJECTED:
                return None  # respinsă: nu se aduce alta în locul ei
            if card.get("status") != STATUS_CONFIRMED:
                continue  # provizorie: nu e adevăr de bibliotecă
            self.last_backend = "exact"
            return card
        if exact:
            return None  # doar provizorii/respinse: cinstit „nu există"
        found = self.search(name, limit=1)
        return found[0] if found else None

    def own_function(self, rel: str, name: str,
                     code: Optional[str] = None,
                     budget: int = CARD_ANSWER_BUDGET) -> Optional[str]:
        """Corpul verbatim al unei funcții din fișierul curent (PR #38).

        La reparație, muncitorul își cere propria funcție ca să vadă ce
        a scris — din cea mai bună versiune de pe disc — în loc să o
        rescrie din memorie. Plafonat ca orice răspuns al bibliotecarului.
        """
        if code is None:
            path = self.project_dir / rel
            try:
                if not path.is_file():
                    return None
                code = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
        suffix = Path(rel).suffix.lower()
        pattern = _SIG_PATTERNS.get(suffix)
        if pattern is None:
            return None
        for match in pattern.finditer(code):
            signature = " ".join(match.group(0).split())
            name_match = _NAME_RE.search(signature) or _CPP_NAME_RE.match(signature)
            if not name_match or name_match.group(1).lower() != name.lower():
                continue
            start = code.rfind("\n", 0, match.start()) + 1
            if suffix == ".py":
                lines = code[start:].splitlines()
                if not lines:
                    return None
                indent = len(lines[0]) - len(lines[0].lstrip())
                body = [lines[0]]
                for line in lines[1:]:
                    if line.strip() and (len(line) - len(line.lstrip())) <= indent:
                        break
                    body.append(line)
                text = "\n".join(body).rstrip()
            else:
                brace = code.find("{", match.end())
                semi = code.find(";", match.end())
                if brace == -1 or (0 <= semi < brace):
                    end = code.find("\n", match.start())
                    text = code[start:end if end != -1 else len(code)].rstrip()
                else:
                    depth = 0
                    end = len(code)
                    for idx in range(brace, len(code)):
                        if code[idx] == "{":
                            depth += 1
                        elif code[idx] == "}":
                            depth -= 1
                            if depth == 0:
                                end = idx + 1
                                break
                    text = code[start:end].rstrip()
            header = (f"[your own function {name} from {rel}, verbatim "
                      f"from the best version on disk]")
            answer = header + "\n" + text
            if len(answer) > budget:
                answer = answer[:budget] + "\n... (clipped by the librarian)"
            self.last_backend = "determinist"
            return answer
        return None

    def answer(self, request: str,
               budget: int = CARD_ANSWER_BUDGET) -> Optional[str]:
        """Răspunsul bibliotecarului la o cerere NEED_FUNC.

        `NEED_FUNC: togglePlayPause` -> fișa funcției.
        `NEED_FUNC: ?cum opresc melodia` -> căutare semantică, top fișe.
        Doar esențialul, plafonat. None când biblioteca nu are nimic.
        """
        request = (request or "").strip()
        if not request:
            return None
        if request.startswith("?"):
            cards = self.search(request[1:].strip())
            if not cards:
                return None
            return "\n\n".join(render_card_answer(c) for c in cards)[:budget]
        # PR #38: la reparație, propria funcție din fișierul curent se
        # aduce verbatim înaintea fișei — muncitorul vede ce a scris.
        owner, _, func_name = request.rpartition(".")
        candidates: list[tuple[str, str]] = []
        if owner and func_name:
            for rel in self._cards:
                if Path(rel).stem.lower() == owner.lower():
                    candidates.append((rel, func_name))
            if self.working_file and Path(self.working_file).stem.lower() == owner.lower():
                candidates.append((self.working_file, func_name))
        elif self.working_file:
            candidates.append((self.working_file, request))
        for rel, func in candidates:
            own = self.own_function(rel, func, budget=budget)
            if own:
                return own
        card = self.card_for(func_name if owner else request,
                             owner=owner if owner else "")
        if card is None:
            return None
        return render_card_answer(card, budget)
