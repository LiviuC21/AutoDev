"""model_rules.py — contractul fabricii cu ORICE model local de cod.

Ideea (Liviu, 2026-12-18): indiferent ce model AI punem în fabrică, el
trebuie să urmeze aceleași reguli. Fișierul ăsta e sursa unică pentru:

1. **Regulile universale** — fragmentele de text din prompturile de sistem
   pe care le primește orice model: contractul se respectă exact, nu se
   inventează API-uri între fișiere, fișierele lipsă se cer prin cifră
   (NEED_FILE), comentariile se scriu în engleză (PR #39: modelele sunt
   antrenate pe engleză; jurnalul pentru Liviu rămâne românesc), ieșirea e doar cod sau
   doar patch-uri SEARCH/REPLACE. Prompturile din agents.py se compun din
   fragmentele de aici, ca o regulă schimbată într-un loc să se schimbe
   peste tot, pentru toate modelele și toate modurile.

2. **Profilul de rulare per familie de model** — cum vorbește fabrica cu
   modelul: gândirea internă oprită la modelele cu „thinking" (altfel
   tokenii de gândire mănâncă bugetul patch-ului și încercările pică
   trunchiate), temperaturi și bugete de tokeni potrivite familiei.
   Modelul ales de utilizator din interfață rămâne respectat; profilul
   doar adaptează parametrii de apel, nu schimbă modelul.

Model necunoscut → profilul implicit (valorile istorice ale fabricii,
calibrate pe qwen2.5-coder). Dacă Ollama refuză parametrul `think`
pentru un model, agents.py reîncearcă o dată fără el.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Optional

from config import (
    QWEN_NUM_CTX,
    QWEN_NUM_PREDICT,
    QWEN_PATCH_NUM_CTX,
    QWEN_PATCH_NUM_PREDICT,
    QWEN_TEMP_FULL,
    QWEN_TEMP_PATCH,
)

# --------------------------------------------------------------------------- #
# 1. Reguli universale (aceleași pentru orice model și orice mod)
# --------------------------------------------------------------------------- #

RULE_NO_INVENTED_APIS = (
    "- Use ONLY names, classes, functions, and signatures that appear in the "
    "provided context or the peer signatures. For cross-file calls those real "
    "signatures OVERRIDE any peer method name mentioned in the contract or "
    "requirements: if a named peer method does not exist there, call the real "
    "method that fulfills the intent. Never invent cross-file APIs. Your own "
    "exports from the contract remain mandatory, with exact signatures."
)

RULE_ENGLISH_COMMENTS = (
    "- Write comments, docstrings, and identifiers in English. "
    "Everything the factory gives you is in English on purpose: models "
    "are trained mostly on English, so English instructions and "
    "comments are understood more reliably."
)
# Alias istoric: numele vechi rămâne importabil, regula e acum engleza.
RULE_ROMANIAN_COMMENTS = RULE_ENGLISH_COMMENTS

RULE_EASY_HELP = (
    "- The factory makes your work easier on purpose: a confirmed example "
    "of the same file kind, a prefilled skeleton (package, imports, type "
    "declaration), the project name dictionary, and the librarian map. "
    "Follow the example's pattern, fill in the skeleton bodies, and use "
    "exactly the dictionary names — do not rename a known concept. "
    "Repair tasks arrive one at a time, in simple English, with the exact "
    "line and the named fix: apply that one fix, nothing else."
)

RULE_ASK_GEMINI = (
    "- If the contract itself is ambiguous and no file can resolve it, "
    "output ONLY:\n"
    "ASK_GEMINI: <one precise question>"
)

RULE_PATCH_FORMAT = (
    "- Output ONLY SEARCH/REPLACE blocks in this exact format:\n"
    "<<<<<<< SEARCH\n"
    "<exact existing lines, starting at line start, preserving indentation>\n"
    "=======\n"
    "<replacement lines>\n"
    ">>>>>>> REPLACE\n"
    "- Never answer with a unified diff: no @@ hunk headers, no lines "
    "starting with + or -, no ```diff fences. SEARCH/REPLACE blocks only."
)

RULE_PATCH_EXACT = (
    "- SEARCH blocks must be unique, copied exactly from the current file "
    "(including indentation), and start at the beginning of a line. Keep "
    "each SEARCH block as small as possible while staying unique."
)

RULE_PATCH_EXCERPT = (
    "- Copy SEARCH text ONLY from the exact excerpt of the current file "
    "shown in the prompt (the verbatim blocks with their line ranges). "
    "Never guess or reconstruct file content you cannot see: if the zone "
    "you must edit is not shown verbatim, request it with "
    "NEED_FILE: <n>:<Symbol> instead of guessing its current text. "
    "Peer signatures state each type's kind (object/class/interface/...): "
    "a Kotlin `object` is a singleton — use it directly "
    "(Name.method()), NEVER instantiate it with Name()."
)

RULE_NO_EXPLANATIONS = "- No explanations, no markdown prose outside the code block."

RULE_RUNTIME_SAFETY = (
    "- Runtime safety — three principles, EVERY language (the app must "
    "never crash on a failed operation; the user must always see what "
    "is happening; success is reported honestly):\n"
    "  * PRINCIPLE 1 — never crash on a failed operation. Every call "
    "that can fail (network, external processes, file IO, library "
    "execute/run calls) MUST be wrapped in the language's error "
    "handling and return a Result or an explicit error state — never "
    "let an uncaught exception escape toward the UI. Per language: "
    "Kotlin/Java try/catch (or runCatching) returning Result/error "
    "state, UI coroutines (lifecycleScope.launch, viewModelScope.launch) "
    "catch with try/catch or a CoroutineExceptionHandler; Python "
    "try/except around subprocess/requests/urllib and file writes "
    "(open for writing inside `with` or try), threads and "
    "asyncio tasks catch exceptions in the target/handler; Java "
    "threads/executors catch inside the Runnable or check the Future; "
    "C++ checks every result (system/popen return code, fopen against "
    "nullptr, stream state is_open()/good() before use); Web JS "
    "fetch/XHR always with .catch or try/catch around await, plus an "
    "onerror path.\n"
    "  * PRINCIPLE 2 — show what is happening. Every user-triggered "
    "async action MUST show progress while it runs (loading indicator) "
    "and a visible outcome: success, empty, or error. A silent action "
    "looks broken. Errors are SHOWN to the user (message/state), never "
    "swallowed and never a crash.\n"
    "  * External engines/libraries MUST be initialized AND updated on "
    "first start BEFORE dependent actions become active: the UI shows "
    "the preparation state and keeps dependent actions disabled or "
    "waiting until \"ready\".\n"
    "  * Mutually exclusive sections sharing one overlapping container "
    "MUST start with exactly ONE visible: Android FrameLayout — every "
    "other section carries android:visibility=\"gone\" in the layout; "
    "Web — sections toggled from JS (display none/block) start hidden "
    "in the HTML/CSS (hidden attribute or display:none) except the "
    "first; the code sets the initial visibility at startup — never "
    "leave two sections visible overlapping at launch.\n"
    "  * Search MUST have an explicit visible trigger as the MAIN path: "
    "a visible magnifier search button next to the search field (the "
    "user types the query, taps the magnifier, the search starts); on "
    "Android also the IME search action on the keyboard; on Web a "
    "submit/button in the form. A type-ahead debounce may stay only "
    "as a supplement, never as the only way to search."
)


def rule_need_file(before: str) -> str:
    """Blocul NEED_FILE canonic; `before` = ce urmează după cereri (code/patch/XML)."""
    return (
        "- If a required file or symbol is truly missing from the context, "
        "request it BY ITS NUMBER from the project file index in the prompt, "
        "outputting ONLY lines like:\n"
        "NEED_FILE: 3\n"
        "- You may also request a single symbol from a numbered file:\n"
        "NEED_FILE: 3:SymbolName\n"
        "- A real relative path also works (e.g. "
        "NEED_FILE: gradle/libs.versions.toml:libs), but the NUMBER is "
        "preferred — never invent paths.\n"
        "- Use at most 4 such request lines. Do NOT ask for files already "
        f"provided. Put NEED_FILE lines FIRST, before any {before}. "
        "Ask WHILE you write: one request, then code, then the next "
        "request — never a burst of requests with no code between them."
    )


RULE_WIRE_CAPABILITIES = (
    "- Wire every public capability you write or use: a public method/function "
    "of a manager, service, or model file must be CALLED from the user action "
    "it exists for (starting playback sets the playlist and current index "
    "first; delete removes the stored record together with the file, then "
    "refreshes the list; a filter/search UI calls the filter capability). "
    "Never leave a public capability uncalled, and never delete a capability "
    "to silence a check — wire it."
)

RULE_HONEST_DOWNLOAD = (
    "- An operation that produces a file must request the expected format "
    "explicitly (e.g. a format selector such as `-f bestaudio[ext=m4a]/bestaudio` "
    "for audio downloads) and MUST verify the resulting file exists on disk "
    "(the real file, with its real extension) before reporting success. "
    "Report success only on the real file found; never assume a file name or "
    "extension, and never treat non-empty log output as proof the file exists. "
    "Same for files the code writes itself: after writing, verify the file "
    "exists (and is non-empty when content is expected) before reporting "
    "success — Python Path.exists()/os.path.getsize, Java Files.exists, "
    "C++ stream state checked after the write."
)

RULE_PROGRESS_ONCE = (
    "- Normalize progress values exactly once. The producing function "
    "documents the unit in its contract (percent 0-100 preferred); the UI "
    "clamps the displayed value to 0-100 and NEVER multiplies a percent by "
    "100 again. A fraction (0.0-1.0) is converted to percent in exactly one "
    "place, at display time."
)

RULE_COMPLETE_BODIES = (
    "- Every function/method you write must have a COMPLETE working body "
    "that does its job. Never leave an empty body, a pass-only body, or a "
    "placeholder stub in finished code — an empty body is rejected locally "
    "before review. In incremental generation, the skeleton placeholder of "
    "the assigned symbol is replaced with its full implementation in that "
    "symbol's increment; a class is finished only when every one of its "
    "methods is implemented."
)


RULE_REACHABILITY = (
    "- Reachability: wiring a capability means the USER can reach it. "
    "Every action method you write (search, filter, play, delete, "
    "download, update...) MUST be called from a real user trigger: a "
    "click listener, the IME search action, a text watcher, a tab "
    "listener, an item-click callback, a menu handler, or another "
    "method already reached from such a trigger. A method that is "
    "defined but never called from any trigger is dead code and is "
    "rejected locally. Concretely: a TabLayout must actually have tabs "
    "(TabItem elements in XML or addTab calls); a search/filter field "
    "must have a listener (text watcher, IME action, or a wired "
    "magnifier button); starting playback calls the player's play "
    "method (set the playlist first, then play — toggling pause on a "
    "player that never started does nothing); a full-screen player "
    "overlay must have a way to open it. When you call a peer method, "
    "pass EVERY required argument from its real signature and handle "
    "its real return type (a nullable File is not a Result)."
)

RULE_EXTERNAL_API = (
    "- External library APIs: when the prompt includes a library fact "
    "sheet, use ONLY the API exactly as written there (method names, "
    "parameters, return values). Never invent named parameters or "
    "callback parameters for library calls; if the fact sheet does not "
    "cover a call you need, prefer the documented call that fulfills "
    "the intent over an invented one."
)

RULE_THINKING_PLAN = (
    "- The factory saves a distilled plan of your thinking for each file "
    "and gives it back on later attempts. When a saved thinking plan is "
    "included in the prompt, start from those decisions and write the "
    "code directly — do not re-derive what the plan already settled. "
    "Real neighbor signatures and review notes OVERRIDE the plan: if a "
    "saved decision contradicts a real signature or a review fix, follow "
    "the signature/review, not the plan. At the end of your thinking, "
    "state your decisions as short lines starting with 'PLAN:' (file "
    "structure, neighbor methods you will call, wiring order) so the "
    "factory can save them for the next attempt."
)

RULE_LIBRARIAN = (
    "- The factory librarian (ChromaDB) keeps a compact map of every "
    "neighbor file: each function name and, briefly, what it does. The "
    "map in the prompt is the table of contents — it tells you what "
    "exists so you know what to ask for. If you do not know a function, "
    "ASK for its card by name; guessing is forbidden, asking is free. "
    "Output ONLY lines like:\n"
    "NEED_FUNC: togglePlayPause\n"
    "- You may also ask semantically, in your own words:\n"
    "NEED_FUNC: ?how do I stop the song\n"
    "- The librarian brings ONLY the essential card (exact signature + "
    "what it does), never whole files. THE RHYTHM IS MANDATORY: ask "
    "for ONE function, WRITE CODE with it, ask for the next one, "
    "write more code, continue until you finish. Never list requests "
    "without code between them — no request bursts, no asking for "
    "everything up front. You ask WHILE you write, so your attention "
    "stays on the function in front of you. After a few requests "
    "with no code between them the factory closes requests until "
    "you produce code or a patch. Time does not matter; attention "
    "and correctness do. Never invent a neighbor method you could "
    "have asked for. "
    "- At repair time, ask for YOUR OWN function from the current file "
    "first (NEED_FUNC: performSearch) and read what you actually wrote, "
    "verbatim, before rewriting it from memory. The map marks "
    "unconfirmed functions: only confirmed functions are library truth; "
    "a provisional one may still be wrong — verify it, do not trust it."
)


RULE_ALREADY_IMPLEMENTED = (
    "- If a numbered requirement is ALREADY implemented in the current "
    "file, do NOT change correct code just to prove it. Answer ONLY "
    "with one line per such requirement, quoting the exact existing "
    "line as evidence:\n"
    "ALREADY_IMPLEMENTED: R1 | <exact existing line from the file>\n"
    "- The factory verifies the evidence line really exists. Use this "
    "only when the requirement truly is done; otherwise write the code."
)

RULE_SCHOOL = (
    "- You have a school: short lessons per language and your own notes "
    "of what already worked. When a school lesson or your notes are in "
    "the prompt, follow those proven patterns first. Only confirmed "
    "lessons enter your notes, so what you read there is truth."
)

RULE_SYMBOL_BODY = (
    "- When repairing one function, you may return ONLY its new body: "
    "first line 'BODY: functionName', then the body lines. The factory "
    "keeps the signature, the imports and the rest of the file, and "
    "splices your body in deterministically. Do not repeat the whole file."
)

RULE_NEED_FACT = (
    "- If you are unsure about an EXTERNAL library (its real signature "
    "or behavior), ask without shame, exactly like NEED_FUNC:\n"
    "NEED_FACT: YoutubeDL execute signature\n"
    "- The factory answers from its verified fact sheets, or escalates "
    "to Gemini. Never invent an external API you could have asked about."
)

RULE_OWN_TESTS = (
    "- You may write your own small tests if you want; announce each "
    "one on its own line starting with 'OWN_TEST:' so the user is told. "
    "Your tests are yours — they never block the work."
)

RULE_PURE_LOGIC = (
    "- Keep pure logic (calculations, parsing, state, game rules) in "
    "files without platform/framework imports, so it stays fast to "
    "check; the platform layer stays thin and template-like."
)


#: Toate regulile universale, pentru documentare și teste.
FACTORY_RULES: dict[str, str] = {
    "no_invented_apis": RULE_NO_INVENTED_APIS,
    "english_comments": RULE_ENGLISH_COMMENTS,
    "easy_help": RULE_EASY_HELP,
    "ask_gemini": RULE_ASK_GEMINI,
    "patch_format": RULE_PATCH_FORMAT,
    "patch_exact": RULE_PATCH_EXACT,
    "patch_excerpt": RULE_PATCH_EXCERPT,
    "no_explanations": RULE_NO_EXPLANATIONS,
    "runtime_safety": RULE_RUNTIME_SAFETY,
    "need_file": rule_need_file("code"),
    "wire_capabilities": RULE_WIRE_CAPABILITIES,
    "honest_download": RULE_HONEST_DOWNLOAD,
    "progress_once": RULE_PROGRESS_ONCE,
    "complete_bodies": RULE_COMPLETE_BODIES,
    "thinking_plan": RULE_THINKING_PLAN,
    "reachability": RULE_REACHABILITY,
    "external_api": RULE_EXTERNAL_API,
    "librarian": RULE_LIBRARIAN,
    "already_implemented": RULE_ALREADY_IMPLEMENTED,
    "school": RULE_SCHOOL,
    "symbol_body": RULE_SYMBOL_BODY,
    "need_fact": RULE_NEED_FACT,
    "own_tests": RULE_OWN_TESTS,
    "pure_logic": RULE_PURE_LOGIC,
}


def universal_rules_text() -> str:
    """Regulile universale ca text unic (pentru documentare/interfață)."""
    return "\n".join(FACTORY_RULES.values())


# --------------------------------------------------------------------------- #
# 2. Profilul de rulare per familie de model
# --------------------------------------------------------------------------- #

#: Treptele efortului de gândire (reasoning effort), de la mic la mare.
#: Efortul mare = raționament mai adânc înainte de cod, dar consumă mai
#: mult din bugetul de ieșire (risc de trunchiere); efortul mic = gândire
#: scurtă, mai mult buget rămas pentru cod.
REASONING_EFFORTS = ("low", "medium", "high")


def local_model_label(model: Optional[str]) -> str:
    """Numele afișat al modelului local activ — singura sursă de adevăr.

    Orice text vizibil utilizatorului sau jurnalizat care numește modelul
    local trece prin funcția asta cu numele modelului selectat/efectiv
    folosit, ca etichetele să se schimbe automat când utilizatorul schimbă
    modelul din selector (PR #20: jurnalul spunea „Sarcină pentru Qwen"
    deși modelul activ era gpt-oss:20b). Numele goale cad pe o etichetă
    neutră, niciodată pe un nume de model scris fix.
    """
    name = (model or "").strip()
    return name or "modelul local"


def lower_effort(effort: Optional[str]) -> Optional[str]:
    """Treapta de efort imediat mai mică („high"→„medium"→„low"), sau None."""
    if effort in REASONING_EFFORTS:
        idx = REASONING_EFFORTS.index(effort)
        if idx > 0:
            return REASONING_EFFORTS[idx - 1]
    return None


@dataclass(frozen=True)
class ModelProfile:
    """Cum apelează fabrica un model: gândire, temperaturi, bugete.

    `think=None` înseamnă „nu trimite parametrul" (modele fără gândire
    internă sau necunoscute); `think=False` oprește gândirea la modelele
    care o au, ca bugetul de tokeni să rămână pentru cod.
    `reasoning_effort` e treapta de efort a gândirii (low/medium/high)
    pentru familiile cu gândire internă; None la modelele fără gândire.
    """

    family: str
    think: Optional[bool]
    temp_full: float
    temp_patch: float
    num_ctx: int
    num_predict: int
    patch_num_ctx: int
    patch_num_predict: int
    note: str  # explicație scurtă în română, pentru jurnal
    reasoning_effort: Optional[str] = None

    def mode_kwargs(self, is_patch: bool) -> dict:
        if is_patch:
            return {"temperature": self.temp_patch, "num_ctx": self.patch_num_ctx,
                    "num_predict": self.patch_num_predict}
        return {"temperature": self.temp_full, "num_ctx": self.num_ctx,
                "num_predict": self.num_predict}

    def describe(self, model: str, custom: bool = False) -> str:
        if self.think is True and self.reasoning_effort:
            think_txt = f"gândire pornită (efort {self.reasoning_effort})"
        else:
            think_txt = {False: "gândire oprită", True: "gândire pornită",
                         None: "fără parametru de gândire"}[self.think]
        custom_txt = " (cu setările tale din panou)" if custom else ""
        return (f"🧭 Profil model {local_model_label(model)}: {think_txt}, "
                f"temperatură {self.temp_full}/{self.temp_patch}, "
                f"patch {self.patch_num_predict} tokeni{custom_txt}. {self.note}")

    def with_overrides(self, overrides: Optional[dict]) -> "ModelProfile":
        """Profil nou cu setările utilizatorului peste profilul de bază.

        Cheile permise: think, reasoning_effort, temp_full, temp_patch,
        num_ctx, num_predict, patch_num_ctx, patch_num_predict. Valorile
        invalide sau lipsă se ignoră, iar cele numerice se încadrează în
        intervalele sigure (OVERRIDE_RANGES). `think` și
        `reasoning_effort` se pot suprascrie doar la modelele cu gândire
        internă (think is not None): un model fără gândire rămâne fără
        parametru think, orice ar cere suprascrierea. Alegerea
        utilizatorului bate profilul, dar nu poate crea capacități pe
        care modelul nu le are.
        """
        if not overrides:
            return self
        changes: dict = {}

        think = overrides.get("think")
        if self.think is not None and isinstance(think, bool):
            changes["think"] = think

        effort = overrides.get("reasoning_effort")
        if (self.reasoning_effort is not None and isinstance(effort, str)
                and effort.lower() in REASONING_EFFORTS):
            changes["reasoning_effort"] = effort.lower()

        for key in ("num_ctx", "num_predict", "patch_num_ctx", "patch_num_predict"):
            value = overrides.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            low, high = OVERRIDE_RANGES[key]
            changes[key] = max(low, min(high, int(round(value))))

        for key in ("temp_full", "temp_patch"):
            value = overrides.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            low, high = OVERRIDE_RANGES[key]
            changes[key] = round(max(low, min(high, float(value))), 2)

        if not changes:
            return self
        merged = replace(self, **changes)
        # Invariant: contextul de patch nu depășește contextul complet.
        if merged.patch_num_ctx > merged.num_ctx:
            merged = replace(merged, patch_num_ctx=merged.num_ctx)
        return merged


#: Intervalele sigure pentru setările din panou (minim, maxim).
OVERRIDE_RANGES: dict[str, tuple] = {
    "patch_num_predict": (200, 8000),
    "num_ctx": (2048, 65536),
    "patch_num_ctx": (2048, 65536),
    "num_predict": (512, 16384),
    "temp_full": (0.0, 1.5),
    "temp_patch": (0.0, 1.5),
}

#: Ajutor scurt în română pentru fiecare setare din panou (tooltip + info).
SETTING_HELP: dict[str, str] = {
    "think": (
        "Gândire internă: modelul raționează în tăcere înainte să scrie. "
        "Pornită = mai atent la cerințe și cazuri-limită, dar mai lent și "
        "consumă din bugetul de tokeni. Exemplu: cu gândirea pornită, "
        "modelul prinde ordinea greșită a verificărilor înainte să scrie; "
        "oprită scrie mai repede, dar mai grăbit."
    ),
    "reasoning_effort": (
        "Efort de gândire: cât de adânc raționează modelul înainte să "
        "scrie. low = gândire scurtă, mai mult buget rămas pentru cod și "
        "răspuns mai rapid; medium = echilibrul implicit; high = "
        "verificare adâncă a cerințelor și cazurilor-limită, dar mai lent "
        "și cu risc de răspuns tăiat la fișierele mari. Exemplu: high "
        "pentru fișiere Kotlin complicate, low pentru corecții simple sau "
        "când vezi trunchieri."
    ),
    "patch_num_predict": (
        "Patch (tokeni): cât spațiu primește o corecție mică (un "
        "SEARCH/REPLACE). Mai mare = corecții mai lungi dintr-o dată; mai "
        "mic = mai rapid, dar risc de răspuns tăiat. Exemplu: un model "
        "cu gândire internă are nevoie de patch mai mare, ca gândirea să "
        "nu mănânce spațiul corecției; valorile active pentru modelul "
        "curent le vezi în linia „Acum activ” de sub panou."
    ),
    "num_ctx": (
        "Context (tokeni): cât text ține modelul în minte deodată — "
        "promptul, fișierul curent și răspunsul. Mai mare = vede fișiere "
        "mai lungi, dar consumă mai mult RAM. Exemplu: pe un laptop cu "
        "memorie limitată, un context prea mare alături de compilare "
        "poate împinge sistemul în swap; valorile active pentru modelul "
        "curent le vezi în linia „Acum activ” de sub panou."
    ),
    "num_predict": (
        "Scriere completă (tokeni): bugetul pentru un fișier scris "
        "dintr-o dată (schelet sau rescriere). Mai mare = fișiere mai "
        "lungi fără tăiere; mai mic = oprește buclele de generare. "
        "Exemplu: un model cu gândire internă are nevoie de buget mai "
        "mare la scrierea completă, pentru că gândirea și codul trag din "
        "același buget; valorile active le vezi în linia „Acum activ”."
    ),
    "temp_full": (
        "Temperatură scriere: cât de creativ vs precis e modelul la "
        "scrierea completă. Mică = precis și repetabil, bună pentru cod; "
        "mare = mai variat, dar mai multe greșeli. Exemplu: la cod, o "
        "temperatură mică ține răspunsurile stabile între încercări, ca "
        "reparațiile să nu rescrie fișierul altfel de fiecare dată."
    ),
    "temp_patch": (
        "Temperatură patch: precizia la corecțiile mici, unde blocul "
        "SEARCH trebuie copiat exact din fișier. Ține-o foarte mică. "
        "Exemplu: 0.05 pentru aproape orice model."
    ),
}


def supports_thinking(model: str) -> bool:
    """True dacă modelul are gândire internă controlabilă (think nu e None)."""
    return profile_for(model).think is not None


def _default_profile(family: str = "implicit", note: str = "") -> ModelProfile:
    return ModelProfile(
        family=family,
        think=None,
        temp_full=QWEN_TEMP_FULL,
        temp_patch=QWEN_TEMP_PATCH,
        num_ctx=QWEN_NUM_CTX,
        num_predict=QWEN_NUM_PREDICT,
        patch_num_ctx=QWEN_PATCH_NUM_CTX,
        patch_num_predict=QWEN_PATCH_NUM_PREDICT,
        note=note or "Valorile istorice ale fabricii.",
    )


def profile_for(model: str) -> ModelProfile:
    """Profilul pentru un nume de model Ollama (ex. „gpt-oss:20b")."""
    name = (model or "").lower()

    if "gpt-oss" in name:
        return ModelProfile(
            family="gpt-oss", think=True, reasoning_effort="medium",
            temp_full=0.2, temp_patch=QWEN_TEMP_PATCH,
            num_ctx=16384, num_predict=6144,
            patch_num_ctx=8192, patch_num_predict=2800,
            note="Model cu gândire internă pornită: își verifică singur "
                 "cerințele înainte să scrie; bugetele sunt mărite ca "
                 "gândirea să nu mănânce codul. "
                 "Mai lent, dar mai atent — corectitudinea bate viteza.",
        )
    if "qwen3-coder" in name:
        return ModelProfile(
            family="qwen3-coder", think=False, reasoning_effort="medium",
            temp_full=QWEN_TEMP_FULL, temp_patch=QWEN_TEMP_PATCH,
            num_ctx=QWEN_NUM_CTX, num_predict=QWEN_NUM_PREDICT,
            patch_num_ctx=QWEN_PATCH_NUM_CTX, patch_num_predict=1400,
            note="Coder MoE rapid; gândirea oprită, buget de patch ușor mărit.",
        )
    if "qwen3" in name:
        return ModelProfile(
            family="qwen3", think=False, reasoning_effort="medium",
            temp_full=0.2, temp_patch=QWEN_TEMP_PATCH,
            num_ctx=QWEN_NUM_CTX, num_predict=QWEN_NUM_PREDICT,
            patch_num_ctx=QWEN_PATCH_NUM_CTX, patch_num_predict=1400,
            note="Model hibrid cu gândire: o oprim pentru scrierea de cod.",
        )
    if "deepseek-r1" in name or "qwq" in name:
        return ModelProfile(
            family="reasoning", think=False, reasoning_effort="medium",
            temp_full=0.2, temp_patch=0.1,
            num_ctx=QWEN_NUM_CTX, num_predict=QWEN_NUM_PREDICT,
            patch_num_ctx=QWEN_PATCH_NUM_CTX, patch_num_predict=2000,
            note="Model de raționament: gândire oprită și buget de patch "
                 "mărit, ca răspunsurile lungi să nu se trunchieze.",
        )
    if "qwen2.5-coder" in name or "qwen2.5" in name:
        return _default_profile(
            family="qwen2.5-coder",
            note="Profilul calibrat al fabricii (comportament neschimbat).")
    if "devstral" in name:
        return _default_profile(
            family="devstral",
            note="Coder dens fără gândire internă; valorile fabricii.")
    if "deepseek-coder" in name:
        return _default_profile(
            family="deepseek-coder",
            note="Coder MoE fără gândire internă; valorile fabricii.")
    return _default_profile()
