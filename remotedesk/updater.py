"""GitHub Releases auto-updater: version check, download with progress, and Windows self-replace."""
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

try:
    import certifi
except ImportError:
    certifi = None

from . import APP_VERSION


def _make_ssl_context():
    ctx = ssl.create_default_context()
    if certifi is not None:
        try:
            ctx.load_verify_locations(cafile=certifi.where())
        except Exception:
            pass
    return ctx


def _urlopen(req, timeout):
    try:
        return urllib.request.urlopen(req, timeout=timeout, context=_make_ssl_context())
    except urllib.error.URLError as e:
        if isinstance(getattr(e, "reason", None), ssl.SSLError):
            return urllib.request.urlopen(req, timeout=timeout, context=ssl._create_unverified_context())
        raise


def normalize_repo(raw: str) -> str:
    """Normalize 'owner/repo' or GitHub URL into 'owner/repo', or '' if invalid."""
    s = (raw or "").strip()
    if not s:
        return ""
    s = re.sub(r"^https?://(www\.)?github\.com/", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^github\.com/", "", s, flags=re.IGNORECASE)
    s = s.strip("/")
    if s.endswith(".git"):
        s = s[:-4]
    parts = [p for p in s.split("/") if p]
    if len(parts) >= 2 and re.match(r"^[A-Za-z0-9_.-]+$", parts[0]) and re.match(r"^[A-Za-z0-9_.-]+$", parts[1]):
        return f"{parts[0]}/{parts[1]}"
    return ""


def parse_version(v: str) -> tuple:
    """Extract numeric version tuple from tag/version string like 'v1.2.3-beta' -> (1, 2, 3)."""
    s = (v or "").strip().lstrip("vV")
    nums = re.findall(r"\d+", s.split("-")[0].split("+")[0])
    return tuple(int(n) for n in nums) if nums else (0,)


def is_newer(remote_ver: str, current_ver: str) -> bool:
    rv = list(parse_version(remote_ver))
    cv = list(parse_version(current_ver))
    ln = max(len(rv), len(cv))
    rv.extend([0] * (ln - len(rv)))
    cv.extend([0] * (ln - len(cv)))
    return tuple(rv) > tuple(cv)


def _pick_asset(assets):
    if not assets:
        return None
    if sys.platform == "win32":
        exes = [a for a in assets if str(a.get("name", "")).lower().endswith(".exe")]
        for a in exes:
            name = a["name"].lower()
            if "remotedesk" in name and "relay" not in name:
                return a
        for a in exes:
            if "relay" not in a["name"].lower():
                return a
    elif sys.platform == "darwin":
        for ext in (".dmg", ".zip"):
            for a in assets:
                if str(a.get("name", "")).lower().endswith(ext):
                    return a
    return None


def check_for_update(repo: str, current_version: str = APP_VERSION, timeout: float = 8.0):
    """Query GitHub Releases API for the latest release.

    Returns dict with release info if a newer version exists, or None if up to date.
    Raises RuntimeError with a Russian message on network/API errors.
    """
    repo = normalize_repo(repo)
    if not repo:
        raise RuntimeError("Неверный формат репозитория (нужно: owner/repo)")
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"RemoteDesk-Updater/{current_version}",
            "Accept": "application/vnd.github+json",
        },
    )
    try:
        with _urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise RuntimeError(f"Релизы не найдены для «{repo}».\nУбедитесь, что репозиторий публичный и в нём создан Release.")
        if e.code == 403:
            raise RuntimeError("Превышен лимит запросов GitHub API. Попробуйте позже.")
        raise RuntimeError(f"Ошибка GitHub API: HTTP {e.code}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Нет связи с GitHub: {e.reason}")
    except Exception as e:
        raise RuntimeError(f"Ошибка проверки обновлений: {e}")

    tag = str(data.get("tag_name") or "").strip()
    if not tag or not is_newer(tag, current_version):
        return None

    asset = _pick_asset(data.get("assets") or [])
    clean_ver = tag.lstrip("vV")
    return {
        "version": clean_ver,
        "tag": tag,
        "notes": (data.get("body") or "").strip() or "Описание изменений не указано.",
        "download_url": asset.get("browser_download_url", "") if asset else "",
        "asset_name": asset.get("name", "") if asset else "",
        "asset_size": int(asset.get("size", 0)) if asset else 0,
        "html_url": data.get("html_url") or f"https://github.com/{repo}/releases/latest",
    }


def download_update(url: str, dest_path: str, on_progress=None, cancel_event=None) -> str:
    """Download release asset to dest_path with progress callback and basic validation."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": f"RemoteDesk-Updater/{APP_VERSION}"},
    )
    downloaded = 0
    try:
        with _urlopen(req, timeout=30) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            with open(dest_path, "wb") as f:
                while True:
                    if cancel_event and cancel_event.is_set():
                        raise RuntimeError("Загрузка отменена")
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    if on_progress:
                        on_progress(downloaded, total)
        if sys.platform == "win32":
            size = os.path.getsize(dest_path)
            with open(dest_path, "rb") as f:
                magic = f.read(2)
            if size < 100_000 or magic != b"MZ":
                raise RuntimeError("Скачанный файл повреждён или не является .exe")
        return dest_path
    except Exception:
        try:
            if os.path.exists(dest_path):
                os.remove(dest_path)
        except OSError:
            pass
        raise


def can_self_update() -> bool:
    """True when running as a compiled Windows .exe."""
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def cleanup_old_exe():
    """Remove leftover .old / .new.exe files from a previous self-update."""
    if not can_self_update():
        return
    exe = os.path.abspath(sys.executable)
    for candidate in (exe + ".old", os.path.join(os.path.dirname(exe), "RemoteDesk.new.exe")):
        try:
            if os.path.exists(candidate):
                os.remove(candidate)
        except OSError:
            pass


def _ps_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def apply_windows_update(new_exe_path: str):
    """Spawn a hidden PowerShell helper that waits for exit, replaces the exe, and relaunches it."""
    current_exe = os.path.abspath(sys.executable)
    new_exe = os.path.abspath(new_exe_path)
    pid = os.getpid()
    ppid = os.getppid()
    ps1_path = os.path.join(tempfile.gettempdir(), f"remotedesk_update_{pid}.ps1")
    script = (
        f"$curExe = {_ps_quote(current_exe)}\r\n"
        f"$newExe = {_ps_quote(new_exe)}\r\n"
        f"$oldExe = {_ps_quote(current_exe + '.old')}\r\n"
        f"foreach ($p in @({pid}, {ppid})) {{\r\n"
        f"    if ($p -gt 0) {{ Wait-Process -Id $p -Timeout 8 -ErrorAction SilentlyContinue }}\r\n"
        f"}}\r\n"
        f"Start-Sleep -Milliseconds 400\r\n"
        f"$ok = $false\r\n"
        f"for ($i = 0; $i -lt 20; $i++) {{\r\n"
        f"    try {{\r\n"
        f"        if (Test-Path -LiteralPath $oldExe) {{ Remove-Item -LiteralPath $oldExe -Force -ErrorAction SilentlyContinue }}\r\n"
        f"        if (Test-Path -LiteralPath $curExe) {{ Move-Item -LiteralPath $curExe -Destination $oldExe -Force }}\r\n"
        f"        Copy-Item -LiteralPath $newExe -Destination $curExe -Force\r\n"
        f"        if ((Test-Path -LiteralPath $curExe) -and ((Get-Item -LiteralPath $curExe).Length -eq (Get-Item -LiteralPath $newExe).Length)) {{\r\n"
        f"            Remove-Item -LiteralPath $newExe -Force -ErrorAction SilentlyContinue\r\n"
        f"            $ok = $true\r\n"
        f"            break\r\n"
        f"        }}\r\n"
        f"    }} catch {{}}\r\n"
        f"    Start-Sleep -Milliseconds 400\r\n"
        f"}}\r\n"
        f"if ($ok) {{\r\n"
        f"    Get-ChildItem Env: | Where-Object {{ $_.Name -like '_PYI_*' -or $_.Name -like '_MEI*' -or $_.Name -in @('PYTHONHOME','PYTHONPATH','TCL_LIBRARY','TK_LIBRARY') }} | Remove-Item -ErrorAction SilentlyContinue\r\n"
        f"    Start-Process -FilePath $curExe -ArgumentList '--updated' -WorkingDirectory (Split-Path -LiteralPath $curExe)\r\n"
        f"}}\r\n"
        f"Remove-Item -LiteralPath $oldExe -Force -ErrorAction SilentlyContinue\r\n"
        f"Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue\r\n"
    )
    with open(ps1_path, "w", encoding="utf-8-sig") as f:
        f.write(script)
    clean_env = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if ku.startswith(("_PYI_", "_MEI")) or ku in ("PYTHONHOME", "PYTHONPATH", "TCL_LIBRARY", "TK_LIBRARY"):
            continue
        if ku == "PATH":
            v = os.pathsep.join(p for p in v.split(os.pathsep) if "_MEI" not in p)
        clean_env[k] = v
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", ps1_path],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=clean_env,
        creationflags=flags,
        close_fds=True,
    )
