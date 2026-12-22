"""librarian.py — bibliotecarul fabricii (PR #37, designul lui Liviu).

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
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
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

FISE_DIRNAME = ".autodev/fise"
CHROMA_DIRNAME = ".autodev/chroma"
CHROMA_COLLECTION = "autodev-biblioteca"

# Modelul de embeddings: mic, rulează pe GPU prin Ollama (VRAM liber).
# Se poate schimba din mediu fără cod: AUTODEV_EMBED_MODEL.
DEFAULT_EMBED_MODEL = "nomic-embed-text"
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"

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

# Dicționar mic verb EN -> frază RO, pentru descrierea scurtă derivată din
# nume. Descrierea nu inventează dincolo de cod: e traducerea numelui.
_VERB_RO = {
    "play": "redă", "pause": "pune pauză / oprește redarea", "toggle": "comută",
    "resume": "reia", "stop": "oprește", "seek": "mută poziția de redare",
    "next": "următoarea", "previous": "anterioara", "prev": "anterioara",
    "rewind": "dă înapoi", "forward": "dă înainte",
    "download": "descarcă", "search": "caută", "filter": "filtrează",
    "delete": "șterge", "remove": "elimină", "add": "adaugă",
    "get": "întoarce", "set": "setează", "load": "încarcă", "save": "salvează",
    "update": "actualizează", "init": "inițializează", "extract": "extrage",
    "create": "creează", "build": "construiește", "check": "verifică",
    "show": "afișează", "hide": "ascunde", "open": "deschide", "close": "închide",
    "start": "pornește", "refresh": "reîmprospătează", "persist": "persistă",
    "parse": "parsează", "format": "formatează", "handle": "tratează",
    "setup": "configurează", "wire": "leagă", "bind": "leagă",
    "duration": "durata", "progress": "progresul", "playlist": "lista de redare",
    "song": "melodia", "songs": "melodiile", "library": "biblioteca",
    "engine": "motorul", "stream": "fluxul audio", "url": "adresa",
    "file": "fișierul", "state": "starea", "listener": "ascultătorul",
    "change": "schimbarea", "current": "curentă", "all": "toate",
}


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
        rest = " ".join(_VERB_RO.get(w, w) for w in words[1:])
        return f"Comută {rest} (pornește/oprește)"
    parts = [_VERB_RO.get(w, w) for w in words]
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
        })
    return cards


def render_file_card(rel: str, cards: list[dict]) -> str:
    """Fișa text a unui fișier (harta lui): nume, semnătură, ce face pe scurt."""
    out = [f"# Fișa funcțiilor — {rel}", ""]
    if not cards:
        out.append("(nicio funcție publică încă)")
    for card in cards:
        out.append(f"## {card['name']}")
        out.append(f"- semnătură: `{card['signature']}`")
        if card.get("summary"):
            out.append(f"- ce face: {card['summary']}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def parse_file_card(text: str, rel: str = "") -> list[dict]:
    """Recitește fișele dintr-o fișă text salvată (drumul fără ChromaDB)."""
    cards: list[dict] = []
    current: Optional[dict] = None
    for line in (text or "").splitlines():
        if line.startswith("## "):
            current = {"name": line[3:].strip(), "signature": "", "summary": "",
                       "file": rel, "private": False}
            cards.append(current)
        elif current is not None and line.startswith("- semnătură:"):
            current["signature"] = line.split(":", 1)[1].strip().strip("`")
            current["private"] = bool(re.search(r"\bprivate\b", current["signature"]))
        elif current is not None and line.startswith("- ce face:"):
            current["summary"] = line.split(":", 1)[1].strip()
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
        cards = [c for c in cards_by_file[rel] if not c.get("private")]
        if not cards:
            continue
        block_lines = [f"{rel}:"]
        for card in cards:
            summary = (card.get("summary") or "").strip()
            block_lines.append(f"  {card['name']}" + (f" — {summary}" if summary else ""))
        block = "\n".join(block_lines)
        if used + len(block) > budget:
            omitted.append(rel)
            continue
        parts.append(block)
        used += len(block) + 1
    if omitted:
        parts.append(
            f"({len(omitted)} fișier(e) omise din hartă pentru buget — "
            f"cere fișa funcției pe nume: NEED_FUNC: <nume>; omise: {', '.join(omitted[:8])})")
    if not parts:
        return ""
    return ("[harta compactă — funcțiile vecinilor și ce fac pe scurt; "
            "semnătura exactă se cere cu NEED_FUNC: <nume>]\n" + "\n".join(parts))


def render_card_answer(card: dict, budget: int = CARD_ANSWER_BUDGET) -> str:
    """Răspunsul bibliotecarului: doar fișa cerută, esențialul."""
    lines = [f"[fișa funcției {card['name']} din {card['file']}]",
             f"semnătură: {card['signature']}"]
    if card.get("summary"):
        lines.append(f"ce face: {card['summary']}")
    return "\n".join(lines)[:budget]


# --------------------------------------------------------------------------- #
# Căutarea deterministă (plasa de siguranță fără ChromaDB)
# --------------------------------------------------------------------------- #

def _fold(text: str) -> str:
    """Minuscule fără diacritice, pentru potrivire pe cuvinte-cheie."""
    decomposed = unicodedata.normalize("NFKD", (text or "").lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


_STOPWORDS = {"cum", "care", "unde", "cand", "când", "pentru", "vreau",
              "the", "how", "what", "where", "when", "with", "from"}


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


def deterministic_search(cards: list[dict], query: str,
                         limit: int = SEARCH_TOP_K) -> list[dict]:
    """Căutare pe nume exact + cuvinte-cheie din nume/descriere/semnătură."""
    query = (query or "").strip()
    if not query:
        return []
    exact = [c for c in cards if c["name"].lower() == query.lower()]
    if exact:
        return exact[:limit]
    q_tokens = _tokens(query)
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
                 use_chroma: Optional[bool] = None) -> None:
        self.project_dir = Path(project_dir)
        self.ollama_url = (ollama_url or os.environ.get("AUTODEV_OLLAMA_URL")
                           or DEFAULT_OLLAMA_URL).rstrip("/")
        self.embed_model = (embed_model or os.environ.get("AUTODEV_EMBED_MODEL")
                            or DEFAULT_EMBED_MODEL)
        if use_chroma is None:
            use_chroma = os.environ.get("AUTODEV_LIBRARIAN_CHROMA", "1") != "0"
        self.use_chroma = use_chroma
        self._cards: dict[str, list[dict]] = {}
        self._collection = None
        self._chroma_failed = False
        self.last_backend = "determinist"

    # -- fișe pe disc ---------------------------------------------------- #
    def card_path(self, rel: str) -> Path:
        return self.project_dir / FISE_DIRNAME / f"{rel}.md"

    def update_file(self, rel: str, code: str, requirements: str = "") -> list[dict]:
        """Actualizează fișa fișierului (după fiecare funcție acceptată) + indexul."""
        cards = function_cards(rel, code, requirements)
        self._cards[rel] = cards
        try:
            path = self.card_path(rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(render_file_card(rel, cards), encoding="utf-8")
        except OSError:
            pass  # fișa e ajutor, nu condiție: fabrica nu pică pentru ea
        self._index_cards(rel, cards)
        return cards

    def ensure_cards(self, files: list[str]) -> None:
        """Generează fișele lipsă din codul de pe disc (proiect existent)."""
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
    def _embed(self, texts: list[str]) -> Optional[list[list[float]]]:
        """Embeddings prin Ollama (model mic, pe GPU). None la orice eșec."""
        vectors: list[list[float]] = []
        for text in texts:
            payload = json.dumps({"model": self.embed_model, "prompt": text}).encode()
            request = urllib.request.Request(
                f"{self.ollama_url}/api/embeddings", data=payload,
                headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    data = json.loads(response.read().decode("utf-8", errors="replace"))
            except Exception:
                return None
            vector = data.get("embedding")
            if not isinstance(vector, list) or not vector:
                return None
            vectors.append([float(v) for v in vector])
        return vectors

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
                f"Semnătură: {card['signature']}")

    def _index_cards(self, rel: str, cards: list[dict]) -> None:
        """Indexează fișele fișierului în ChromaDB (la fiecare actualizare)."""
        collection = self._chroma_collection()
        if collection is None or not cards:
            return
        texts = [self._card_text(card) for card in cards]
        vectors = self._embed(texts)
        if vectors is None:
            self._chroma_failed = True
            return
        try:
            collection.upsert(
                ids=[f"{rel}::{card['name']}" for card in cards],
                embeddings=vectors,
                documents=texts,
                metadatas=[{"file": rel, "name": card["name"],
                            "signature": card["signature"],
                            "summary": card.get("summary", "")} for card in cards],
            )
        except Exception:
            self._chroma_failed = True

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
                    cards = [{
                        "name": str(meta.get("name", "")),
                        "signature": str(meta.get("signature", "")),
                        "summary": str(meta.get("summary", "")),
                        "file": str(meta.get("file", "")),
                        "private": False,
                    } for meta in metadatas if meta and meta.get("name")]
                    if cards:
                        self.last_backend = "chromadb"
                        return cards[:limit]
                except Exception:
                    self._chroma_failed = True
            else:
                self._chroma_failed = True
        self.last_backend = "determinist"
        return deterministic_search(self.all_cards(), query, limit)

    def card_for(self, name: str) -> Optional[dict]:
        """Fișa unei funcții cerute pe nume (exact, apoi semantic)."""
        name = (name or "").strip()
        if not name:
            return None
        for card in self.all_cards():
            if card["name"].lower() == name.lower():
                self.last_backend = "determinist"
                return card
        found = self.search(name, limit=1)
        return found[0] if found else None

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
        card = self.card_for(request)
        if card is None:
            return None
        return render_card_answer(card, budget)
