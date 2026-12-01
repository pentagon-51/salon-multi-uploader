import os
import re
import ssl
import sys
import json
import time
import base64
import queue
import shutil
import zipfile
import tempfile
import threading
import subprocess
import py_compile
import urllib.parse
import urllib.request
import urllib.error

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VERSION_JSON_FILE = os.path.join(BASE_DIR, "version.json")
INSTALLED_MARKER = os.path.join(BASE_DIR, ".installed_done")

PUBLIC_REPO_URL = "https://github.com/pentagon-51/salon-multi-uploader.git"

# SSL 검증 오류(구형 OS CA 누락, 백신 HTTPS 감시 등) 발생 시에만 제한적으로 비검증 폴백을 허용하는 공식 GitHub 호스트
ALLOWED_SSL_FALLBACK_HOSTS = {
    "raw.githubusercontent.com",
    "github.com",
    "codeload.github.com",
    "api.github.com",
    "objects.githubusercontent.com",
}

DEFAULT_RELEASE_INFO = {
    "version": "1.0.0",
    "updated_at": "",
    "changelog": "",
    "author": "",
    "repo_url": PUBLIC_REPO_URL,
    "notion_url": "#",
    "youtube_url": "#",
    "chat_url": "https://open.kakao.com/o/gixPiVXi",
    "instagram_url": "#",
}

ALLOWED_EXTENSIONS = {".py", ".html", ".bat", ".ico"}
ALLOWED_EXACT_NAMES = {
    "version.json",
    "LICENSE.txt",
    ".gitignore",
    ".gitattributes",
    "salon_uploader.ico",
    "favicon.png",
    "2-1. 맥북 최초설치.command",
    "2-2. 맥북 프로그램 실행.command",
}
INSTALL_ONLY_FILES = {"0. 처음사용자 안내서.html", "1-1. 윈도우 최초설치.bat"}
EXCLUDED_DEV_FILES = {
    "export_code.py",
    "total_code.txt",
    "check_personal_leak.py",
    "build_release.py",
    "배포판_만들기_및_업로드.command",
    "1-서버재시작.command",
    "2-코드추출기.command",
    "3-업데이트배포.command",
    "AI_RULES.md",
    "salon_uploader_icon.png",
    "planh_uploader.ico",
}
PROTECTED_EXACT_NAMES = {
    "user_profile.json",
    "daily_usage.json",
    "login_credentials.json",
    "updater_config.json",
    "client_secret.json",
    "youtube_token.json",
    "token.pickle",
    "token.json",
    "gemini_api_key.txt",
    ".env",
    "app.log",
    ".installed_done",
    ".DS_Store",
}
PROTECTED_DIRS = {
    "auth_data",
    "dev_tools",
    "chrome_profile",
    "browser_profile",
    "user_data",
    "playwright_profile",
    "cookies",
    "sessions",
    "blackbox_login",
    "blackbox_upload",
    "blackbox",
    "upload",
    "done",
    "debug_records",
    "temp_thumbs",
    "_old_backup",
    "_설치완료_보관함",
    ".git",
    "__pycache__",
    ".venv",
    "venv",
}
PROTECTED_MEDIA_EXTS = {
    ".mp4", ".mov", ".avi", ".mkv", ".webm", ".gif", ".png", ".jpg", ".jpeg", ".log", ".pickle", ".lnk", ".command",
}


def parse_version(v_str):
    parts = []
    for tok in (v_str or "").strip().lstrip("vV").split("."):
        digits = "".join(ch for ch in tok if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts) if parts else (0,)


def is_newer_version(remote_v, local_v):
    r_clean = (remote_v or "").strip().lstrip("vV")
    l_clean = (local_v or "").strip().lstrip("vV")
    if not r_clean or r_clean == l_clean:
        return False
    return parse_version(r_clean) > parse_version(l_clean)


def parse_github_owner_repo(repo_url=None):
    url = (repo_url or PUBLIC_REPO_URL).strip()
    m = re.search(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url, re.IGNORECASE)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return "pentagon-51", "salon-multi-uploader"


def load_release_info():
    """로컬 version.json을 읽어 버전·공식 채널 링크 정보 반환 (파일 부재/손상 시 안전한 기본값)"""
    info = dict(DEFAULT_RELEASE_INFO)
    if os.path.exists(VERSION_JSON_FILE):
        try:
            with open(VERSION_JSON_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k in DEFAULT_RELEASE_INFO:
                    if k in data and data[k] is not None:
                        info[k] = str(data[k]).strip()
        except Exception:
            pass
    if not info.get("version"):
        info["version"] = "1.0.0"
    if not info.get("repo_url"):
        info["repo_url"] = PUBLIC_REPO_URL
    return info


def read_local_version():
    return load_release_info().get("version", "1.0.0")


def _is_ssl_verify_error(exc):
    """ssl.SSLError 또는 CERTIFICATE_VERIFY_FAILED 계열 URLError 여부 판별"""
    if isinstance(exc, ssl.SSLError):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, ssl.SSLError):
            return True
        msg = f"{exc} {reason or ''}".upper()
        if any(k in msg for k in ("SSL", "CERTIFICATE", "CERT_VERIFY", "LOCAL ISSUER")):
            return True
    msg_all = str(exc or "").upper()
    return any(k in msg_all for k in ("CERTIFICATE_VERIFY_FAILED", "UNABLE TO GET LOCAL ISSUER CERTIFICATE"))


def _urlopen_with_ssl_fallback(req, timeout=10):
    """3단계 SSL 자동 복구 공용 HTTP 통신기:
    1) 시스템 기본 CA 검증(ssl.create_default_context)
    2) SSL 오류 시 certifi CA 번들 검증(ssl.create_default_context(cafile=certifi.where()))
    3) 여전히 SSL 오류이면 공식 GitHub 화이트리스트 호스트에 한해 비검증 폴백"""
    try:
        ctx_default = ssl.create_default_context()
        return urllib.request.urlopen(req, timeout=timeout, context=ctx_default)
    except Exception as first_err:
        if not _is_ssl_verify_error(first_err):
            raise
        last_err = first_err

    # 2단계: certifi CA 번들 검증 재시도
    try:
        import certifi  # type: ignore

        ctx_certifi = ssl.create_default_context(cafile=certifi.where())
        return urllib.request.urlopen(req, timeout=timeout, context=ctx_certifi)
    except ImportError:
        pass
    except Exception as certifi_err:
        if not _is_ssl_verify_error(certifi_err):
            raise
        last_err = certifi_err

    # 3단계: 공식 GitHub 화이트리스트 도메인 한정 비검증 폴백 (화이트리스트 외 도메인은 폴백 금지)
    req_url = req.full_url if hasattr(req, "full_url") else str(req)
    hostname = (urllib.parse.urlparse(req_url).hostname or "").strip().lower()
    if hostname in ALLOWED_SSL_FALLBACK_HOSTS:
        ctx_unverified = ssl._create_unverified_context()
        return urllib.request.urlopen(req, timeout=timeout, context=ctx_unverified)

    raise last_err


def fetch_remote_release_info(repo_url=None, branch="main", timeout=10):
    """퍼블릭 GitHub main 브랜치의 version.json을 조회 (1순위 raw.githubusercontent.com → 2순위 GitHub Contents API)"""
    owner, repo = parse_github_owner_repo(repo_url)
    headers = {
        "User-Agent": "Salon-Multi-Uploader-Updater",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }

    # 1순위: raw.githubusercontent.com 직접 조회
    raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/version.json?t={int(time.time())}"
    raw_err = None
    try:
        req = urllib.request.Request(raw_url, headers=headers)
        with _urlopen_with_ssl_fallback(req, timeout=timeout) as resp:
            raw_text = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw_text)
        if isinstance(data, dict) and str(data.get("version") or "").strip():
            return data
        raw_err = ValueError("원격 version.json 형식이 올바르지 않습니다.")
    except Exception as e:
        raw_err = e

    # 2순위 폴백: GitHub Contents API 조회 후 base64 디코딩
    api_url = f"https://api.github.com/repos/{owner}/{repo}/contents/version.json?ref={branch}"
    try:
        api_headers = dict(headers)
        api_headers["Accept"] = "application/vnd.github+json"
        api_req = urllib.request.Request(api_url, headers=api_headers)
        with _urlopen_with_ssl_fallback(api_req, timeout=timeout) as resp:
            api_payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        b64_content = str(api_payload.get("content") or "").strip()
        if not b64_content:
            raise ValueError("GitHub Contents API 응답에 content가 비어 있습니다.")
        decoded_text = base64.b64decode(b64_content).decode("utf-8", errors="replace")
        data = json.loads(decoded_text)
        if not isinstance(data, dict) or not str(data.get("version") or "").strip():
            raise ValueError("GitHub Contents API version.json 형식이 올바르지 않습니다.")
        return data
    except Exception as api_err:
        raise RuntimeError(f"raw 조회 실패({raw_err}) / API 폴백 실패({api_err})")


def check_public_update(branch="main", timeout=10):
    """원격 version.json과 로컬 version.json 비교 (오프라인/빈 저장소에서도 절대 앱 중단 없음)"""
    local_info = load_release_info()
    local_v = local_info.get("version", "1.0.0")
    repo_url = local_info.get("repo_url") or PUBLIC_REPO_URL
    try:
        remote_info = fetch_remote_release_info(repo_url=repo_url, branch=branch, timeout=timeout)
        remote_v = str(remote_info.get("version") or "").strip().lstrip("vV")
        has_update = is_newer_version(remote_v, local_v)
        return {
            "ok": True,
            "has_update": has_update,
            "local_version": local_v,
            "remote_version": remote_v,
            "changelog": str(remote_info.get("changelog") or "").strip(),
            "updated_at": str(remote_info.get("updated_at") or "").strip(),
            "remote_info": remote_info,
            "local_info": local_info,
        }
    except Exception as e:
        return {
            "ok": False,
            "has_update": False,
            "local_version": local_v,
            "remote_version": "",
            "changelog": "",
            "updated_at": "",
            "local_info": local_info,
            "error": str(e),
        }


def is_allowed_code_file(rel_path, skip_install_files=False):
    """업데이트 시 덮어쓸 수 있는 안전한 순수 코드·배포 파일만 허용 (개인 데이터·프로필 100% 보호)"""
    norm = rel_path.replace("\\", "/").lstrip("/")
    if not norm or norm.endswith("/") or ".." in norm.split("/"):
        return False
    parts = norm.split("/")
    # 보호 폴더(개인 데이터, 크롬 프로필, 미디어, .git 등) 하위 파일 일체 차단
    if any(p in PROTECTED_DIRS or p.lower() in PROTECTED_DIRS for p in parts[:-1]):
        return False
    fname = parts[-1]
    low_fname = fname.lower()
    if (
        fname in EXCLUDED_DEV_FILES
        or fname in PROTECTED_EXACT_NAMES
        or low_fname in PROTECTED_EXACT_NAMES
        or low_fname.endswith("_cookies.json")
        or low_fname.startswith(".env")
        or (low_fname.startswith("total_code") and low_fname.endswith(".txt"))
    ):
        return False
    if skip_install_files and fname in INSTALL_ONLY_FILES:
        return False
    if fname in ALLOWED_EXACT_NAMES:
        return True
    _, ext = os.path.splitext(low_fname)
    if ext in PROTECTED_MEDIA_EXTS:
        return False
    return ext in ALLOWED_EXTENSIONS


def refresh_windows_desktop_shortcut(dest_base):
    """Windows 환경에서 바탕화면에 기존 '미용실 멀티업로더.lnk' 바로가기가 존재하면
    pythonw.exe + launcher.py(검은 CMD 창 없는 스플래시 실행)로 자동 갱신하고,
    pythonw.exe 미탐지 시에만 '1-2. 윈도우 프로그램 실행.bat'으로 안전 폴백."""
    if sys.platform != "win32":
        return False
    abs_base = os.path.abspath(dest_base)
    launcher_py = os.path.join(abs_base, "launcher.py")
    target_bat = os.path.join(abs_base, "1-2. 윈도우 프로그램 실행.bat")
    if not os.path.isfile(launcher_py) and not os.path.isfile(target_bat):
        return False

    # 설치된 pythonw.exe 경로 탐색
    pyw_path = ""
    if sys.executable:
        cand_dir = os.path.dirname(os.path.abspath(sys.executable))
        cand_pyw = os.path.join(cand_dir, "pythonw.exe")
        if os.path.isfile(cand_pyw):
            pyw_path = cand_pyw
    if not pyw_path:
        for base_env in (os.environ.get("LOCALAPPDATA", ""), os.environ.get("ProgramFiles", "")):
            if not base_env:
                continue
            for ver_dir in ("Python312", "Python313", "Python314", "Python311", "Python310"):
                cand = os.path.join(base_env, "Programs", "Python", ver_dir, "pythonw.exe") if base_env == os.environ.get("LOCALAPPDATA", "") else os.path.join(base_env, ver_dir, "pythonw.exe")
                if os.path.isfile(cand):
                    pyw_path = cand
                    break
            if pyw_path:
                break

    ps_cmd = (
        "$d = $env:SNS_DIR.TrimEnd('\\'); "
        "$pyw = $env:SNS_PYW; "
        "$launcher = Join-Path $d 'launcher.py'; "
        "$desk = [Environment]::GetFolderPath('Desktop'); "
        "$lnk = Join-Path $desk '미용실 멀티업로더.lnk'; "
        "if (Test-Path $lnk) { "
        "$ws = New-Object -ComObject WScript.Shell; "
        "$s = $ws.CreateShortcut($lnk); "
        "if ($pyw -and (Test-Path $pyw) -and (Test-Path $launcher)) { "
        "$s.TargetPath = $pyw; "
        "$s.Arguments = '\"' + $launcher + '\"'; "
        "} else { "
        "$s.TargetPath = Join-Path $d '1-2. 윈도우 프로그램 실행.bat'; "
        "$s.Arguments = ''; "
        "}; "
        "$s.WorkingDirectory = $d; "
        "$s.Description = '미용실 멀티업로더'; "
        "$ico = Join-Path $d 'assets\\salon_uploader.ico'; "
        "if (-not (Test-Path $ico)) { $ico = Join-Path $d 'salon_uploader.ico' }; "
        "if (Test-Path $ico) { $s.IconLocation = $ico + ',0' }; "
        "$s.Save() "
        "}"
    )
    try:
        env = dict(os.environ)
        env["SNS_DIR"] = abs_base
        env["SNS_PYW"] = pyw_path
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        return proc.returncode == 0
    except Exception:
        return False


def ensure_runtime_packages(report=None):
    """기존 배포판 사용자 원클릭 업데이트 시 필수 런타임 모듈(imageio-ffmpeg, certifi) 미설치면 조용히 자동 설치.
    오프라인/일시 오류 시 업데이트 전체를 실패시키지 않고 경고만 보고 후 정상 완료."""
    def _rep(pct, msg):
        if callable(report):
            try:
                report(pct, msg)
            except Exception:
                pass

    missing_pkgs = []
    try:
        import imageio_ffmpeg  # noqa: F401
    except Exception:
        missing_pkgs.append("imageio-ffmpeg")
    try:
        import certifi  # noqa: F401
    except Exception:
        missing_pkgs.append("certifi")

    if not missing_pkgs:
        return {"ok": True, "already_installed": True}

    pkg_label = ", ".join(missing_pkgs)
    _rep(95, f"필수 런타임 모듈({pkg_label}) 자동 설치 중...")
    run_kwargs = {
        "capture_output": True,
        "text": True,
        "timeout": 180,
    }
    if sys.platform == "win32":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    py_exe = sys.executable
    if sys.platform == "win32" and os.path.basename(py_exe).lower() == "pythonw.exe":
        cand_py = os.path.join(os.path.dirname(py_exe), "python.exe")
        if os.path.isfile(cand_py):
            py_exe = cand_py

    cmd = [py_exe, "-m", "pip", "install", "--quiet"] + missing_pkgs
    try:
        proc = subprocess.run(cmd, **run_kwargs)
        if proc.returncode == 0:
            _rep(97, f"필수 런타임 모듈({pkg_label}) 자동 설치 완료!")
            return {"ok": True, "installed": True, "packages": missing_pkgs}
        if sys.platform == "darwin":
            retry_cmd = [py_exe, "-m", "pip", "install", "--break-system-packages", "--quiet"] + missing_pkgs
            proc2 = subprocess.run(retry_cmd, **run_kwargs)
            if proc2.returncode == 0:
                _rep(97, f"필수 런타임 모듈({pkg_label}) 자동 설치 완료!")
                return {"ok": True, "installed": True, "packages": missing_pkgs}
        _rep(97, f"⚠️ 필수 런타임 모듈({pkg_label}) 자동 설치를 건너뛰었습니다 (업데이트는 정상 완료).")
        return {"ok": False, "warning": True}
    except Exception as e:
        _rep(97, f"⚠️ 필수 런타임 모듈({pkg_label}) 자동 설치 중 경고({e}) — 업데이트는 정상 완료됩니다.")
        return {"ok": False, "warning": str(e)}


def apply_public_update(branch="main", report=None, target_dir=None, timeout=30):
    """GitHub main 브랜치 ZIP을 임시 폴더에 받아 문법 검사 후 코드 파일만 안전 덮어쓰기 (개인 데이터 100% 보호)"""
    def _report(pct, msg):
        if callable(report):
            try:
                report(pct, msg)
            except Exception:
                pass

    dest_base = target_dir or BASE_DIR
    local_info = load_release_info()
    owner, repo = parse_github_owner_repo(local_info.get("repo_url") or PUBLIC_REPO_URL)
    zip_url = f"https://github.com/{owner}/{repo}/archive/refs/heads/{branch}.zip"

    tmp_dir = tempfile.mkdtemp(prefix="salon_update_")
    try:
        _report(15, "최신 버전 패키지 다운로드 준비 중...")
        req = urllib.request.Request(
            zip_url,
            headers={
                "User-Agent": "Salon-Multi-Uploader-Updater",
                "Cache-Control": "no-cache",
            },
        )
        zip_path = os.path.join(tmp_dir, "release_main.zip")
        _report(25, "GitHub에서 최신 코드 ZIP 다운로드 중...")
        with _urlopen_with_ssl_fallback(req, timeout=timeout) as resp:
            total_len = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            with open(zip_path, "wb") as out_f:
                while True:
                    chunk = resp.read(32768)
                    if not chunk:
                        break
                    out_f.write(chunk)
                    downloaded += len(chunk)
                    if total_len > 0:
                        pct = 25 + int(min(1.0, downloaded / total_len) * 35)
                    else:
                        pct = min(60, 25 + int((downloaded / (1024 * 1024)) * 20))
                    _report(pct, f"최신 버전 다운로드 중... ({downloaded // 1024} KB)")

        _report(65, "개인 데이터 보호 필터 적용 및 순수 코드 추출 중...")
        extract_root = os.path.join(tmp_dir, "extracted")
        os.makedirs(extract_root, exist_ok=True)
        extracted_files = []
        skip_install_files = os.path.exists(os.path.join(dest_base, ".installed_done"))
        new_version_from_zip = ""

        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                parts = member.filename.replace("\\", "/").split("/")
                if len(parts) < 2:
                    continue
                rel_path = "/".join(parts[1:])
                if not is_allowed_code_file(rel_path, skip_install_files=skip_install_files):
                    continue
                dst_path = os.path.join(extract_root, *rel_path.split("/"))
                os.makedirs(os.path.dirname(dst_path), exist_ok=True)
                with zf.open(member, "r") as src_f, open(dst_path, "wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f)
                extracted_files.append((rel_path, dst_path))
                if rel_path == "version.json":
                    try:
                        with open(dst_path, "r", encoding="utf-8") as vf:
                            vj = json.load(vf)
                        new_version_from_zip = str(vj.get("version") or "").strip()
                    except Exception:
                        pass

        if not extracted_files:
            return {"ok": False, "msg": "다운로드된 패키지에서 반영할 코드 파일을 찾지 못했습니다."}

        py_files = [dst for _, dst in extracted_files if dst.lower().endswith(".py")]
        _report(80, f"파이썬 코드 문법 안전 검사 중 ({len(py_files)}개)...")
        for py_path in py_files:
            py_compile.compile(py_path, doraise=True)

        _report(92, "검증 완료! 개인 데이터를 유지한 채 코드 파일 반영 중...")
        updated_count = 0
        for rel_path, src_path in extracted_files:
            final_dst = os.path.join(dest_base, *rel_path.split("/"))
            os.makedirs(os.path.dirname(final_dst), exist_ok=True)
            try:
                with open(src_path, "rb") as sf:
                    new_bytes = sf.read()
                if os.path.exists(final_dst):
                    try:
                        with open(final_dst, "rb") as df:
                            if df.read() == new_bytes:
                                continue
                    except Exception:
                        pass
                if final_dst.lower().endswith(".bat"):
                    tmp_new = final_dst + ".new"
                    try:
                        with open(tmp_new, "wb") as nf:
                            nf.write(new_bytes)
                        os.replace(tmp_new, final_dst)
                        updated_count += 1
                    except PermissionError:
                        try:
                            if os.path.exists(tmp_new):
                                os.remove(tmp_new)
                        except Exception:
                            pass
                        continue
                else:
                    shutil.copy2(src_path, final_dst)
                    if final_dst.lower().endswith(".command"):
                        try:
                            os.chmod(final_dst, 0o755)
                        except Exception:
                            pass
                    updated_count += 1
            except PermissionError:
                continue

        # 하위 폴더(uploaders/, assets/)로 이관된 구 루트 파일 자동 정리 (동일 파일이 새 폴더에 존재할 때만)
        for rel_path, _ in extracted_files:
            norm_rel = rel_path.replace("\\", "/")
            if norm_rel.startswith("uploaders/") and norm_rel.endswith("_uploader.py"):
                legacy_root = os.path.join(dest_base, os.path.basename(norm_rel))
                new_sub = os.path.join(dest_base, *norm_rel.split("/"))
                if os.path.isfile(new_sub) and os.path.isfile(legacy_root):
                    try:
                        os.remove(legacy_root)
                    except Exception:
                        pass
            elif norm_rel in ("assets/favicon.png", "assets/salon_uploader.ico"):
                legacy_root = os.path.join(dest_base, os.path.basename(norm_rel))
                new_sub = os.path.join(dest_base, *norm_rel.split("/"))
                if os.path.isfile(new_sub) and os.path.isfile(legacy_root):
                    try:
                        os.remove(legacy_root)
                    except Exception:
                        pass

        refresh_windows_desktop_shortcut(dest_base)
        ensure_runtime_packages(report=report)

        final_ver = new_version_from_zip or read_local_version()
        _report(100, f"업데이트 완료! (v{final_ver})")
        return {
            "ok": True,
            "new_version": final_ver,
            "updated_count": updated_count,
            "total_files": len(extracted_files),
            "msg": f"v{final_ver} 업데이트 완료! 프로그램을 다시 실행해 주세요. (Windows: 1-2. 윈도우 프로그램 실행.bat / Mac: 2-2. 맥북 프로그램 실행.command)",
        }
    except Exception as e:
        return {"ok": False, "msg": f"업데이트 중 오류가 발생했습니다 (기존 버전은 안전하게 유지됨): {e}"}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def run_with_tk_popup(remote_version):
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("미용실 멀티업로더 자동 업데이트")
    root.resizable(False, False)

    win_w, win_h = 420, 150
    screen_w = root.winfo_screenwidth()
    screen_h = root.winfo_screenheight()
    pos_x = max(0, (screen_w - win_w) // 2)
    pos_y = max(0, (screen_h - win_h) // 2)
    root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
    root.attributes("-topmost", True)

    frame = ttk.Frame(root, padding=18)
    frame.pack(fill="both", expand=True)

    title_lbl = ttk.Label(frame, text="미용실 멀티업로더 자동 업데이트", font=("Malgun Gothic", 11, "bold"))
    title_lbl.pack(anchor="w", pady=(0, 6))

    status_var = tk.StringVar(value=f"새 버전 확인 완료 (v{remote_version}) — 다운로드 준비 중")
    status_lbl = ttk.Label(frame, textvariable=status_var, font=("Malgun Gothic", 9))
    status_lbl.pack(anchor="w", pady=(0, 10))

    bar = ttk.Progressbar(frame, orient="horizontal", length=380, mode="determinate", maximum=100)
    bar.pack(fill="x", pady=(0, 6))
    bar["value"] = 15

    pct_var = tk.StringVar(value="15%")
    pct_lbl = ttk.Label(frame, textvariable=pct_var, font=("Malgun Gothic", 9, "bold"))
    pct_lbl.pack(anchor="e")

    msg_queue = queue.Queue()

    def report(pct, text):
        msg_queue.put(("progress", pct, text))

    def worker():
        apply_public_update(report=report)
        time.sleep(0.5)
        msg_queue.put(("done", 100, ""))

    def poll():
        try:
            while True:
                kind, pct, text = msg_queue.get_nowait()
                if kind == "progress":
                    bar["value"] = pct
                    pct_var.set(f"{pct}%")
                    status_var.set(text)
                elif kind == "done":
                    root.destroy()
                    return
        except queue.Empty:
            pass
        root.after(50, poll)

    threading.Thread(target=worker, daemon=True).start()
    root.after(50, poll)
    root.mainloop()


def run_with_console_fallback(remote_version):
    def report(pct, text):
        print(f"[자동 업데이트 {pct}%] {text}", flush=True)

    apply_public_update(report=report)


def main():
    # 마스터 개발 PC(.git 폴더 존재) 보호: 시작 시 자동 덮어쓰기 방지
    if os.path.exists(os.path.join(BASE_DIR, ".git")):
        sys.exit(0)

    res = check_public_update(timeout=6)
    if not res.get("ok") or not res.get("has_update"):
        sys.exit(0)

    remote_version = res.get("remote_version") or ""
    try:
        run_with_tk_popup(remote_version)
    except Exception:
        run_with_console_fallback(remote_version)


if __name__ == "__main__":
    main()
