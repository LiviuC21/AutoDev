"""config.py — constante, setări (.env) și utilitare de cale pentru AutoDev Studio."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ENV_PATH = APP_DIR / ".env"

GEMINI_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
]
GEMINI_MODEL = GEMINI_MODELS[0]
OLLAMA_URL = "http://localhost:11434"
QWEN_MODEL = "qwen2.5-coder:14b"
QWEN_NUM_THREAD = 6                # 0 = auto (toate thread-urile); 4-6 ține laptopul mai rece
QWEN_NUM_CTX = 8192
QWEN_NUM_PREDICT = 4096            # tokeni maximi generați de Qwen per fișier
QWEN_PROMPT_CHAR_BUDGET = 22000    # ~5500-6000 tokeni de prompt, încadrat sigur în QWEN_NUM_CTX = 8192
QWEN_FAST_MODEL = "qwen2.5-coder:7b"   # model rapid opțional (mod hibrid, doar sarcini simple și doar dacă utilizatorul îl activează)
QWEN_PATCH_NUM_CTX = 4096          # context redus la patch-uri (eliberează VRAM); urcă automat la QWEN_NUM_CTX dacă promptul nu încape
QWEN_PATCH_NUM_PREDICT = 1200      # patch-urile sunt scurte; plafonul mic oprește buclele de generare
QWEN_TEMP_FULL = 0.1               # temperatură scriere completă / schelet
QWEN_TEMP_PATCH = 0.05             # temperatură patch / corecții (potrivire exactă SEARCH)
QWEN_KEEP_ALIVE = "20m"            # modelul rămâne cald între fișiere; eliberat la ieșire prin unload()
CONTEXT_CHAR_BUDGET = 12000        # buget de caractere pentru fișierele de context (nu bugetul de prompt Qwen)
MAX_ATTEMPTS = 5                   # încercări per fișier
RUN_TIMEOUT = 12                   # secunde de rulare pentru testul unui fișier
GRADLE_BUILD_TIMEOUT = 1800        # secunde maxime pentru un build Gradle complet

# Decizia lui Liviu (2026-12-25): alegerea «Android» duce DIRECT pe drumul
# nou Python -> APK (robot Chaquopy, designuri + tipuri cu întrebare la
# pornire), pentru că modelul local nu e antrenat pentru Kotlin/Android.
# Ruta veche Kotlin rămâne doar explicită, etichetată clar, niciodată
# implicită: «Android (Kotlin vechi)».
PROJECT_TYPES = ("Python", "Android", "Android (Kotlin vechi)", "Web", "C++", "Java")
LEGACY_ANDROID_TYPE = "Android (Kotlin vechi)"


def is_native_android(project_type: str) -> bool:
    """True doar pentru ruta veche Kotlin, aleasă explicit.

    «Android» simplu înseamnă acum drumul nou Python -> APK (decizia lui
    Liviu din 2026-12-25); căile vechi Kotlin pornesc doar la eticheta
    explicită «Android (Kotlin vechi)», niciodată implicit."""
    return (project_type or "").strip().lower() == LEGACY_ANDROID_TYPE.lower()

STATE_FILENAME = ".autodev_state.json"

IGNORED_DIRS = {
    ".git", ".venv", "venv", "__pycache__", "node_modules", "build",
    ".gradle", ".idea", ".mypy_cache", ".pytest_cache", ".autodev",
    ".build_java", ".build_cpp", "dist",
}

IGNORED_FILES = {".env", STATE_FILENAME, ".DS_Store"}

SOURCE_EXTS = {
    ".py", ".kt", ".java", ".xml", ".kts", ".gradle", ".json",
    ".html", ".htm", ".css", ".js", ".ts",
    ".cpp", ".cc", ".cxx", ".h", ".hpp", ".txt", ".md",
    ".toml", ".properties",
}


class Cancelled(Exception):
    """Ridicată când utilizatorul apasă Stop."""


# --------------------------------------------------------------------------- #
# .env
# --------------------------------------------------------------------------- #
def _parse_env(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def read_env_file() -> dict[str, str]:
    if not ENV_PATH.exists():
        return {}
    try:
        return _parse_env(ENV_PATH.read_text(encoding="utf-8"))
    except OSError:
        return {}


def write_env_values(updates: dict[str, str]) -> None:
    """Actualizează cheile date în .env, păstrând restul; fișierul primește chmod 600."""
    current = read_env_file()
    for key, value in updates.items():
        current[key] = str(value).replace("\n", "").replace("\r", "").strip()
    content = "".join(f"{k}={v}\n" for k, v in current.items())
    tmp = ENV_PATH.parent / f".env.{os.getpid()}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp, ENV_PATH)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    os.chmod(ENV_PATH, 0o600)


@dataclass
class Settings:
    gemini_api_key: str = ""
    gemini_api_keys: list[str] = field(default_factory=list)
    github_token: str = ""
    github_username: str = ""
    github_private: bool = True
    last_dir: str = ""
    last_type: str = "Python"
    ollama_model: str = QWEN_MODEL
    hybrid_fast_model: bool = False  # True = modelul rapid (7B) poate prelua sarcinile simple; False = modelul ales de utilizator e mereu respectat
    open_android_studio: bool = False
    use_vram: bool = True  # PR #40 (regula lui Liviu): modelul/embeddings trec pe VRAM doar dacă există VRAM liber ȘI bifa e pusă; implicit pornită = starea actuală  # True = deschide Android Studio la proiectele Android; False (implicit) = nu-l deschide, ca să nu consume RAM lângă modelul local
    gemini_model: str = GEMINI_MODEL
    ollama_threads: int = QWEN_NUM_THREAD
    # Setările utilizatorului per model local (panoul „Setări model"):
    # {nume_model: {think/temp_full/...}}. Bat profilul din model_rules;
    # validarea valorilor se face în ModelProfile.with_overrides.
    model_overrides: dict = field(default_factory=dict)

    def overrides_for(self, model: str) -> dict:
        """Suprascrierile salvate pentru un model ({} dacă nu are)."""
        value = self.model_overrides.get(model)
        return dict(value) if isinstance(value, dict) else {}

    def set_overrides(self, model: str, overrides: dict) -> None:
        """Salvează suprascrierile unui model; dict gol = revino la profil."""
        if overrides:
            self.model_overrides[model] = dict(overrides)
        else:
            self.model_overrides.pop(model, None)

    @classmethod
    def load(cls) -> "Settings":
        values = read_env_file()

        def pick(key: str) -> str:
            return values.get(key) or os.environ.get(key, "")

        # Încărcăm lista de chei (separate prin virgulă) sau cheia veche
        raw_keys = pick("GEMINI_API_KEYS")
        keys = [k.strip() for k in raw_keys.split(",") if k.strip()]
        legacy_key = pick("GEMINI_API_KEY").strip()
        if legacy_key and legacy_key not in keys:
            keys.insert(0, legacy_key)

        last_type = values.get("LAST_PROJECT_TYPE", "Python")
        gemini_model = values.get("GEMINI_MODEL", GEMINI_MODEL)
        try:
            raw_overrides = json.loads(values.get("MODEL_OVERRIDES_JSON", "") or "{}")
            model_overrides = (
                {str(k): v for k, v in raw_overrides.items() if isinstance(v, dict)}
                if isinstance(raw_overrides, dict) else {}
            )
        except (ValueError, TypeError):
            model_overrides = {}
        try:
            threads = int(values.get("OLLAMA_THREADS", str(QWEN_NUM_THREAD)))
        except ValueError:
            threads = QWEN_NUM_THREAD

        return cls(
            gemini_api_key=keys[0] if keys else "",
            gemini_api_keys=keys,
            github_token=pick("GITHUB_TOKEN"),
            github_username=pick("GITHUB_USERNAME"),
            github_private=values.get("GITHUB_PRIVATE", "true").lower() != "false",
            last_dir=values.get("LAST_PROJECT_DIR", ""),
            last_type=last_type if last_type in PROJECT_TYPES else "Python",
            ollama_model=values.get("OLLAMA_MODEL", QWEN_MODEL) or QWEN_MODEL,
            hybrid_fast_model=values.get("HYBRID_FAST_MODEL", "0").strip().lower() in ("1", "true", "yes"),
            open_android_studio=values.get("OPEN_ANDROID_STUDIO", "0").strip().lower() in ("1", "true", "yes"),
            use_vram=values.get("USE_VRAM", "1").strip().lower() in ("1", "true", "yes"),
            gemini_model=gemini_model if gemini_model in GEMINI_MODELS else GEMINI_MODEL,
            ollama_threads=max(0, min(32, threads)),
            model_overrides=model_overrides,
        )

    def save(self) -> None:
        clean_keys = [k.strip() for k in self.gemini_api_keys if k.strip()]
        self.gemini_api_keys = clean_keys
        self.gemini_api_key = clean_keys[0] if clean_keys else ""
        write_env_values({
            "GEMINI_API_KEY": self.gemini_api_key,
            "GEMINI_API_KEYS": ",".join(clean_keys),
            "GITHUB_TOKEN": self.github_token,
            "GITHUB_USERNAME": self.github_username,
            "GITHUB_PRIVATE": "true" if self.github_private else "false",
            "LAST_PROJECT_DIR": self.last_dir,
            "LAST_PROJECT_TYPE": self.last_type,
            "OLLAMA_MODEL": self.ollama_model,
            "HYBRID_FAST_MODEL": "1" if self.hybrid_fast_model else "0",
            "OPEN_ANDROID_STUDIO": "1" if self.open_android_studio else "0",
            "USE_VRAM": "1" if self.use_vram else "0",
            "GEMINI_MODEL": self.gemini_model,
            "OLLAMA_THREADS": str(self.ollama_threads),
            "MODEL_OVERRIDES_JSON": json.dumps(
                self.model_overrides, ensure_ascii=False, separators=(",", ":")),
        })

# --------------------------------------------------------------------------- #
# Utilitare de cale
# --------------------------------------------------------------------------- #
def safe_join(base: str | Path, rel: str) -> Path:
    """Îmbină base + rel și garantează că rezultatul rămâne în interiorul lui base."""
    if "\x00" in rel:
        raise ValueError("Cale cu caracter NUL respinsă")
    base_path = Path(base).resolve()
    rel = rel.strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.lstrip("/")
    if not rel:
        raise ValueError("Cale goală")
    target = (base_path / rel).resolve()
    if target != base_path and base_path not in target.parents:
        raise ValueError(f"Cale în afara proiectului: {rel}")
    return target


def list_project_files(project_dir: str | Path, limit: int = 300) -> list[str]:
    """Listează fișierele-sursă ale proiectului (căi relative POSIX, sortate).

    Sar peste directoarele ignorate, fișierele interne (.env, stare, temporare)
    și fișierele care nu sunt surse cunoscute.
    """
    base = Path(project_dir)
    found: list[str] = []
    if not base.is_dir():
        return found
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)
        for name in sorted(files):
            if name in IGNORED_FILES or name.endswith(".tmp"):
                continue
            if Path(name).suffix.lower() not in SOURCE_EXTS and name not in (
                "settings.gradle.kts", "build.gradle.kts",
            ):
                continue
            found.append(Path(root, name).relative_to(base).as_posix())
            if len(found) >= limit:
                return found
    return found


def slugify_repo(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")
    return slug or "autodev-project"

ANDROID_TEMPLATE_DIR = Path.home() / "Proiecte" / "_AndroidTemplate"
ANDROID_STUDIO_CMD = "android-studio"
