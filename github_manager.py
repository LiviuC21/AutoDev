"""github_manager.py — creează repo-ul pe GitHub (REST), face commit și push cu token mascat în log."""
from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import requests

from config import IGNORED_DIRS, IGNORED_FILES, Cancelled, Settings, slugify_repo
from runner import Emit, RunResult, stream_command

API = "https://api.github.com"
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
# .gitignore derivat din config: directoarele interne (.autodev, .build_java, .build_cpp,
# dist…) și fișierele interne (.env, .autodev_state.json) nu ajung niciodată pe GitHub.
GITIGNORE_ENTRIES = (
    tuple(sorted(f"{d}/" for d in IGNORED_DIRS))
    + tuple(sorted(IGNORED_FILES))
    + ("*.pyc",)
)
INTERNAL_PATHS = tuple(sorted(IGNORED_DIRS)) + tuple(sorted(IGNORED_FILES))


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "AutoDev-Studio",
    }


def _api_message(response: requests.Response) -> str:
    try:
        return str(response.json().get("message", response.text[:200]))
    except ValueError:
        return response.text[:200]


def ensure_remote_repo(settings: Settings, repo: str, emit: Emit) -> tuple[bool, str, str]:
    """Verifică dacă repo-ul există; dacă nu, îl creează. Returnează (ok, mesaj, owner)."""
    token, user = settings.github_token.strip(), settings.github_username.strip()
    emit(f"Verific repo-ul {user}/{repo} pe GitHub…")
    try:
        response = requests.get(f"{API}/repos/{user}/{repo}", headers=_headers(token), timeout=20)
        if response.status_code == 200:
            emit("Repo-ul există deja pe GitHub.")
            return True, response.json().get("html_url", ""), response.json().get("owner", {}).get("login", user)
        if response.status_code == 401:
            return False, "Token GitHub invalid sau expirat (HTTP 401).", user
        if response.status_code != 404:
            return False, f"GitHub a răspuns HTTP {response.status_code}: {_api_message(response)}", user

        emit(f"Repo-ul nu există. Îl creez ({'privat' if settings.github_private else 'public'})…")
        response = requests.post(
            f"{API}/user/repos", headers=_headers(token), timeout=30,
            json={"name": repo, "private": settings.github_private,
                  "description": "Creat cu AutoDev Studio", "auto_init": False},
        )
    except requests.RequestException as exc:
        return False, f"Eroare de rețea către GitHub: {str(exc).replace(token, '***')}", user

    if response.status_code == 201:
        data = response.json()
        emit(f"✔ Repo creat: {data.get('html_url', '')}")
        return True, data.get("html_url", ""), data.get("owner", {}).get("login", user)
    if response.status_code in (401, 403):
        return False, (f"GitHub a refuzat crearea repo-ului (HTTP {response.status_code}): "
                       f"{_api_message(response)}. Token-ul are nevoie de permisiunea `repo`."), user
    if response.status_code == 422:
        return False, (f"Nu pot crea repo-ul: {_api_message(response)}. Dacă există deja un repo cu acest nume "
                       "la care token-ul nu are acces, verifică username-ul și permisiunile."), user
    return False, f"Crearea repo-ului a eșuat (HTTP {response.status_code}): {_api_message(response)}", user


def _git_quiet(project: Path, *args: str) -> subprocess.CompletedProcess:
    """Rulează git fără să afișeze nimic (pentru verificări interne)."""
    import os
    env = os.environ.copy()
    env.update(GIT_ENV)
    return subprocess.run(["git", *args], cwd=str(project), capture_output=True, text=True,
                          timeout=30, env=env, errors="replace")


def _ensure_gitignore(project: Path, emit: Emit) -> None:
    path = project / ".gitignore"
    existing = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.exists() else []
    normalized = {line.strip().rstrip("/") for line in existing}
    missing = [entry for entry in GITIGNORE_ENTRIES if entry.rstrip("/") not in normalized]
    if not missing and path.exists():
        return
    lines = existing + missing
    path.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")
    emit(f"✔ .gitignore actualizat ({', '.join(missing) if missing else 'creat'})")


def _untrack_internal_files(project: Path) -> None:
    """Scoate din index fișierele interne comise de versiuni vechi (rămân pe disc)."""
    _git_quiet(project, "rm", "-r", "--cached", "--ignore-unmatch", "--", *INTERNAL_PATHS)


def _is_non_fast_forward(out: str) -> bool:
    lowered = out.lower()
    return "rejected" in lowered or "non-fast-forward" in lowered or "fetch first" in lowered


def _conflicted_files(project: Path) -> list[str]:
    result = _git_quiet(project, "diff", "--name-only", "--diff-filter=U")
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _push_with_rebase(project: Path, git, emit: Emit) -> tuple[int, str, list[str]]:
    """Push; la respingere non-fast-forward, rebase automat și o singură reîncercare.

    Returnează (cod, ieșire, fișiere în conflict). Succesul există doar după un
    push confirmat; niciodată force push. La conflict de rebase, starea se
    restaurează cu `rebase --abort` și fișierele în conflict sunt numite.
    """
    rc, out = git("push", "-u", "origin", "main", timeout=300)
    if rc == 0 or not _is_non_fast_forward(out):
        return rc, out, []

    emit("⚠ Push respins: repo-ul de pe GitHub are commit-uri pe care nu le ai local. "
         "Fac singur `git pull --rebase --autostash` și reîncerc push-ul o dată.")
    rc_pull, out_pull = git("pull", "--rebase", "--autostash", "origin", "main", timeout=300)
    if rc_pull != 0:
        conflicts = _conflicted_files(project)
        if (project / ".git" / "rebase-merge").exists() or (project / ".git" / "rebase-apply").exists():
            git("rebase", "--abort")
            emit("↩ Rebase oprit și starea restaurată (`git rebase --abort`); nimic nu s-a pierdut.")
        if conflicts:
            emit(f"✘ Conflict la rebase în: {', '.join(conflicts)}. "
                 "Pasul manual exact: deschide fișierele, alege varianta bună, apoi "
                 "`git add <fișier>`, `git rebase --continue`, `git push`. "
                 "Nu fac force push fără aprobarea ta.")
        else:
            emit("✘ `git pull --rebase` a eșuat fără conflict numit; verifică jurnalul de mai sus. "
                 "Nu fac force push fără aprobarea ta.")
        return rc_pull, out + out_pull, conflicts

    emit("✔ Rebase reușit; reîncerc push-ul.")
    rc, out_retry = git("push", "-u", "origin", "main", timeout=300)
    return rc, out + out_pull + out_retry, []


def push_project(project_dir: str | Path, settings: Settings, emit: Emit,
                 cancel: Optional[threading.Event] = None,
                 commit_message: str = "AutoDev Studio: actualizare proiect") -> RunResult:
    """Creează repo-ul (dacă lipsește), face commit și `git push -u origin main`."""
    token, user = settings.github_token.strip(), settings.github_username.strip()
    if not token or not user:
        return RunResult(False, "Lipsește token-ul sau username-ul GitHub (butonul Setări).")
    if shutil.which("git") is None:
        return RunResult(False, "Comanda `git` nu este instalată (sudo pacman -S git).")
    project = Path(project_dir).resolve()
    if not project.is_dir():
        return RunResult(False, f"Folderul proiectului nu există: {project}")

    repo = slugify_repo(project.name)
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    ok, info, owner = ensure_remote_repo(settings, repo, emit)
    if not ok:
        emit(f"✘ {info}")
        return RunResult(False, "Nu am putut pregăti repo-ul pe GitHub.", info)

    secrets = tuple({token, quote(token, safe="")})

    def git(*args: str, timeout: float = 120) -> tuple[int, str]:
        rc, out, timed_out = stream_command(
            ["git", *args], project, emit, timeout, cancel, env=GIT_ENV, secrets=secrets)
        return (124 if timed_out else rc), out

    _ensure_gitignore(project, emit)

    if not (project / ".git").exists():
        rc, out = git("init", "-b", "main")
        if rc != 0:  # git vechi, fără opțiunea -b
            rc, out = git("init")
            if rc == 0:
                rc, out = git("symbolic-ref", "HEAD", "refs/heads/main")
        if rc != 0:
            return RunResult(False, "git init a eșuat.", out)

    # Identitate locală doar dacă utilizatorul nu are una configurată.
    if not _git_quiet(project, "config", "user.name").stdout.strip():
        git("config", "user.name", user)
    if not _git_quiet(project, "config", "user.email").stdout.strip():
        git("config", "user.email", f"{user}@users.noreply.github.com")

    rc, out = git("add", ".")
    if rc != 0:
        return RunResult(False, "git add a eșuat.", out)
    _untrack_internal_files(project)

    has_changes = bool(_git_quiet(project, "status", "--porcelain").stdout.strip())
    has_head = _git_quiet(project, "rev-parse", "--verify", "HEAD").returncode == 0
    if has_changes:
        rc, out = git("commit", "-m", commit_message)
        if rc != 0:
            return RunResult(False, "git commit a eșuat.", out)
    elif not has_head:
        return RunResult(False, "Nu există nimic de comis (folder gol).")
    else:
        emit("Nicio modificare nouă de comis; trimit commit-urile existente.")

    rc, out = git("branch", "-M", "main")
    if rc != 0:
        return RunResult(False, "Nu am putut seta ramura `main`.", out)

    clean_url = f"https://github.com/{owner}/{repo}.git"
    auth_url = f"https://{quote(owner, safe='')}:{quote(token, safe='')}@github.com/{owner}/{repo}.git"
    has_origin = _git_quiet(project, "remote", "get-url", "origin").returncode == 0
    rc, out = git("remote", "set-url" if has_origin else "add", *(("origin", auth_url) if has_origin else ("origin", auth_url)))
    if rc != 0:
        return RunResult(False, "Nu am putut seta remote-ul `origin`.", out)

    conflicts: list[str] = []
    try:
        rc, out, conflicts = _push_with_rebase(project, git, emit)
    finally:
        # Token-ul nu rămâne scris în .git/config: revenim la URL-ul curat.
        try:
            _git_quiet(project, "remote", "set-url", "origin", clean_url)
        except (OSError, subprocess.SubprocessError):
            pass

    if rc != 0:
        lowered = out.lower()
        if conflicts:
            hint = (f"Conflict la rebase în: {', '.join(conflicts)}; rezolvă manual fișierele, "
                    "apoi `git add`, `git rebase --continue`, `git push`. Fără force push.")
        elif _is_non_fast_forward(out):
            hint = ("Push-ul a rămas respins și după rebase-ul automat; "
                    "verifică jurnalul. Nu fac force push fără aprobarea ta.")
        elif "authentication" in lowered or "403" in lowered or "denied" in lowered:
            hint = "Autentificare refuzată; verifică token-ul (permisiunea `repo`) și username-ul."
        elif rc == 124:
            hint = "Push-ul a depășit 5 minute."
        else:
            hint = f"git push a eșuat (cod {rc})."
        emit(f"✘ {hint}")
        return RunResult(False, hint, out)

    url = f"https://github.com/{owner}/{repo}"
    emit(f"✔ Cod urcat pe GitHub: {url}")
    return RunResult(True, f"Cod urcat pe GitHub: {url}", out)


# ----- PR #59: APK descărcabil pe GitHub Releases ------------------------ #
# Cererea lui Liviu (2026-12-26): «am si apk pe github, ca as vrea sa l pot
# descarca de acolo automat». Binarul NU intră în git (istoricul rămâne
# curat): se publică asset pe un release, cu link direct de descărcare.

UPLOADS_API = "https://uploads.github.com"

_APK_CANDIDATES = (
    ".autodev/python-android/app/build/outputs/apk/debug/app-debug.apk",
    "app/build/outputs/apk/debug/app-debug.apk",
)
_APK_ROOTS = (
    ".autodev/python-android/app/build/outputs/apk",
    "app/build/outputs/apk",
)
_APP_TYPE_LABELS = {
    "normal": "Normală, pe tot ecranul",
    "bubble": "Bulă plutitoare",
    "keyboard": "Tastatură",
    "widget": "Widget",
}
_THEME_LABELS = {
    "luminos": "Luminos curat",
    "intunecat": "Întunecat",
    "colorat": "Colorat jucăuș",
    "elegant": "Elegant minimal",
    "cald": "Cald natural",
}


def find_project_apk(project_dir: str | Path) -> Optional[Path]:
    """APK-ul compilat al proiectului (drumul Python sau Kotlin vechi)."""
    project = Path(project_dir)
    for rel in _APK_CANDIDATES:
        candidate = project / rel
        if candidate.is_file():
            return candidate
    found: list[Path] = []
    for rel in _APK_ROOTS:
        root = project / rel
        if root.is_dir():
            found.extend(root.rglob("*.apk"))
    if not found:
        return None
    return max(found, key=lambda p: p.stat().st_mtime)


def _read_json_quiet(path: Path) -> dict:
    import json
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _release_tag(version: str, project: Path, today: str) -> str:
    clean = "".join(c if (c.isalnum() or c in "._-") else "-"
                    for c in str(version or "1.0").strip()) or "1.0"
    short = ""
    try:
        proc = _git_quiet(project, "rev-parse", "--short", "HEAD")
        if proc.returncode == 0:
            short = proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        short = ""
    tag = f"v{clean}-{today}"
    return f"{tag}-{short}" if short else tag


def publish_apk_release(project_dir: str | Path, settings: Settings, emit: Emit,
                        apk_path: str | Path | None = None,
                        today: str | None = None) -> RunResult:
    """Publică APK-ul ca asset descărcabil pe GitHub Releases.

    Eșecul e numit cinstit și nu strică compilarea/urcarea codului.
    """
    from datetime import date

    token, user = settings.github_token.strip(), settings.github_username.strip()
    if not token or not user:
        return RunResult(False, "APK-ul nu a fost publicat: lipsește token-ul "
                                "sau username-ul GitHub (butonul Setări).")
    project = Path(project_dir).resolve()
    apk = Path(apk_path) if apk_path else find_project_apk(project)
    if apk is None or not apk.is_file():
        return RunResult(False, "APK-ul nu a fost publicat: nu găsesc niciun "
                                "APK compilat în proiect.")
    repo = slugify_repo(project.name)
    app = _read_json_quiet(project / "app.json")
    choice = _read_json_quiet(project / ".autodev" / "python-android-choice.json")
    app_name = str(app.get("name") or project.name).strip() or project.name
    version = str(app.get("version_name") or "1.0").strip() or "1.0"
    app_type = _APP_TYPE_LABELS.get(
        str(choice.get("app_type") or app.get("app_type") or "normal").lower(),
        "Normală, pe tot ecranul")
    theme = _THEME_LABELS.get(str(choice.get("theme") or "").lower(), "")
    size_kb = apk.stat().st_size // 1024
    tag = _release_tag(version, project, today or date.today().isoformat())
    asset_name = f"{slugify_repo(app_name)}-{version}.apk"
    notes_lines = [
        f"APK compilat automat de AutoDev Studio pentru **{app_name}** "
        f"(versiunea {version}).",
        "",
        f"- Tip: {app_type}",
    ]
    if theme:
        notes_lines.append(f"- Design: {theme}")
    notes_lines += [
        f"- Mărime: {size_kb} KB",
        "",
        "Descarcă fișierul `.apk` de mai jos și instalează-l pe telefon. "
        "Dovada finală rămâne testul pe telefon.",
    ]
    body = "\n".join(notes_lines)
    headers = _headers(token)
    manual = (f"Pas manual: pe GitHub, în repo-ul {user}/{repo}, "
              "Releases → Draft a new release → atașează APK-ul din "
              f"{apk}.")

    def fail(reason: str) -> RunResult:
        emit(f"✘ APK-ul nu a fost publicat pe GitHub Releases: {reason} "
             "Compilarea și codul urcat rămân bune.")
        return RunResult(False, f"APK nepublicat: {reason} {manual}")

    emit(f"📦 Public APK-ul pe GitHub Releases ({asset_name}, {size_kb} KB)…")
    try:
        owner = user
        repo_resp = requests.get(f"{API}/repos/{user}/{repo}",
                                 headers=headers, timeout=20)
        if repo_resp.status_code == 200:
            owner = repo_resp.json().get("owner", {}).get("login", user)

        release = None
        for attempt in range(1, 6):
            tag_try = tag if attempt == 1 else f"{tag}-{attempt}"
            resp = requests.post(
                f"{API}/repos/{owner}/{repo}/releases", headers=headers,
                timeout=30,
                json={"tag_name": tag_try,
                      "name": f"{app_name} {version}",
                      "body": body, "draft": False, "prerelease": False})
            if resp.status_code == 201:
                release = resp.json()
                tag = tag_try
                break
            if resp.status_code == 422 and attempt == 1:
                # Tag/release existent: reutilizăm release-ul și înlocuim
                # asset-ul cu același nume, jurnalizat.
                got = requests.get(
                    f"{API}/repos/{owner}/{repo}/releases/tags/{tag}",
                    headers=headers, timeout=20)
                if got.status_code == 200:
                    release = got.json()
                    emit(f"ℹ Release-ul {tag} există deja; înlocuiesc "
                         "APK-ul din el cu cel nou compilat.")
                    for asset in release.get("assets", []):
                        if asset.get("name") == asset_name:
                            requests.delete(
                                f"{API}/repos/{owner}/{repo}/releases/"
                                f"assets/{asset.get('id')}",
                                headers=headers, timeout=20)
                    break
                continue  # tag ocupat fără release citibil: numerotăm
            if resp.status_code == 422:
                continue
            return fail(f"GitHub a răspuns HTTP {resp.status_code}: "
                        f"{_api_message(resp)}.")
        if release is None:
            return fail("nu am putut crea un release cu tag liber.")
        if tag != _release_tag(version, project, today or date.today().isoformat()):
            emit(f"ℹ Tag-ul inițial era ocupat; am publicat pe {tag}.")

        upload_headers = dict(headers)
        upload_headers["Content-Type"] = "application/vnd.android.package-archive"
        up = requests.post(
            f"{UPLOADS_API}/repos/{owner}/{repo}/releases/"
            f"{release.get('id')}/assets",
            headers=upload_headers, params={"name": asset_name},
            data=apk.read_bytes(), timeout=300)
    except requests.RequestException as exc:
        return fail(f"eroare de rețea: {str(exc).replace(token, '***')}.")
    except OSError as exc:
        return fail(f"nu pot citi APK-ul de pe disc: {exc}.")

    if up.status_code not in (200, 201):
        return fail(f"urcarea asset-ului a eșuat (HTTP {up.status_code}): "
                    f"{_api_message(up)}.")
    url = up.json().get("browser_download_url", "")
    if not url:
        url = release.get("html_url", "")
    emit(f"✔ APK descărcabil de pe GitHub: {url}")
    return RunResult(True, f"APK descărcabil: {url}", url)
