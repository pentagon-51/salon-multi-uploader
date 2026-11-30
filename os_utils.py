import os
import re
import sys
import json
import glob
import time
import datetime
import shutil
import threading
import traceback
import subprocess

MOD_KEY = "Meta" if sys.platform == "darwin" else "Control"

# 오픈소스 미용실 범용 기본값 (실제 매장명·주소·지역은 auth_data/user_profile.json에서 동적 로드)
BRANCH_NAME = ""
BRANCH_ADDRESS = ""

ALL_PLATFORM_KEYS = ("yt", "naver", "clip", "ig", "tt", "fb", "fb_page", "pin")


def normalize_branch_name(text, profile=None):
    """문자열 공백 정리 헬퍼 (기존 호출 호환 유지; 특정 매장명 하드코딩 없음)"""
    if text is None:
        return ""
    return str(text)


COMMON_BANNED_TAGS = {
    "shorts",
    "쇼츠",
}

EMPTY_PROFILE_TEMPLATE = {
    "enabled_platforms": list(ALL_PLATFORM_KEYS),
    "salon_name": "",
    "region_keyword": "",
    "designer_name": "",
    "specialty": "",
    "booking_url": "",
    "naver_booking_url": "",
    "blog_categories": [],
    "naver_blog_cat_men": "",
    "naver_blog_cat_women": "",
    "pinterest_board": "",
    "naver_blog_id": "",
    "pinterest_id": "",
    "instagram_id": "",
    "place_search_keyword": "",
    "personal_banned_tags": "",
    "salon_address": "",
    "location_guide": "",
    "parking_guide": "",
    "business_hours": "",
    "prompt_mode": "standard",
    "custom_style_guide": "",
    "onboarding_checks": {},
    "prompt_copied": False,
    "onboarding_step": 0,
    "onboarding_completed": False,
    "is_configured": False,
}

LEGACY_AUTH_EXACT_FILES = (
    "youtube_token.json",
    "client_secret.json",
    "user_profile.json",
    "daily_usage.json",
    "login_credentials.json",
)


def get_base_dir():
    """환경변수(HOME 등)에 의존하지 않고 현재 프로젝트 루트 폴더 경로를 반환"""
    return os.path.dirname(os.path.abspath(__file__))


def get_auth_dir():
    """인증·쿠키·개인설정 전용 폴더(auth_data/) 경로 반환 및 자동 생성"""
    path = os.path.join(get_base_dir(), "auth_data")
    os.makedirs(path, exist_ok=True)
    return path


def get_chrome_profile_dir():
    """영구 전용 크롬 프로필 폴더(auth_data/chrome_profile) 경로 반환 및 자동 생성"""
    path = os.path.join(get_auth_dir(), "chrome_profile")
    os.makedirs(path, exist_ok=True)
    return path


def cleanup_chrome_profile_locks():
    """이전 강제 종료로 남을 수 있는 auth_data/chrome_profile 내 Singleton* / lockfile 잠금 파일 안전 삭제"""
    profile_dir = get_chrome_profile_dir()
    removed = []
    lock_candidates = [
        os.path.join(profile_dir, "SingletonLock"),
        os.path.join(profile_dir, "SingletonCookie"),
        os.path.join(profile_dir, "SingletonSocket"),
        os.path.join(profile_dir, "lockfile"),
        os.path.join(profile_dir, "Default", "LOCK"),
    ]
    for fp in lock_candidates:
        if os.path.lexists(fp):
            try:
                os.remove(fp)
                removed.append(os.path.basename(fp))
            except Exception:
                pass
    return removed


def wait_chrome_profile_unlock(timeout_sec=3.5):
    """Windows 환경에서 직전 크롬 종료 후 영구 프로필(auth_data/chrome_profile) 파일 잠금 해제를 안전 대기.
    잠금 파일이 프로세스에 의해 점유 중(PermissionError/OSError)이면 최대 timeout_sec 동안 0.3초 간격으로 재시도."""
    if sys.platform != "win32":
        cleanup_chrome_profile_locks()
        return True
    profile_dir = get_chrome_profile_dir()
    lock_candidates = [
        os.path.join(profile_dir, "SingletonLock"),
        os.path.join(profile_dir, "SingletonCookie"),
        os.path.join(profile_dir, "SingletonSocket"),
        os.path.join(profile_dir, "lockfile"),
    ]
    deadline = time.time() + max(0.5, float(timeout_sec))
    while True:
        still_locked = False
        for fp in lock_candidates:
            if not os.path.lexists(fp):
                continue
            try:
                os.remove(fp)
            except Exception:
                still_locked = True
        if not still_locked:
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.3)


CHROME_DISALLOWED_SANDBOX_FLAGS = (
    "--no-sandbox",
    "--disable-setuid-sandbox",
)
CHROME_DISALLOWED_BANNER_FLAGS = (
    "--disable-blink-features=automationcontrolled",
)


def _sanitize_chromium_args(args=None):
    """크롬 상단 경고 배너를 유발하는 플래그(--no-sandbox, --disable-setuid-sandbox, --disable-blink-features=AutomationControlled) 제거"""
    raw = list(args) if args is not None else []
    blocked = set(CHROME_DISALLOWED_SANDBOX_FLAGS) | set(CHROME_DISALLOWED_BANNER_FLAGS)
    return [a for a in raw if str(a or "").strip().lower() not in blocked]


def launch_persistent_chromium(
    playwright_obj,
    headless=False,
    viewport=None,
    record_video_dir=None,
    record_video_size=None,
    locale="ko-KR",
    args=None,
    restore_saved_cookies=True,
):
    """전용 영구 크롬 프로필(auth_data/chrome_profile)로 Chrome 채널 우선 실행, 불가 시 기본 Chromium 폴백.
    chromium_sandbox=True 및 ignore_default_args로 크롬 상단 '--no-sandbox' 경고 배너를 원천 제거.
    restore_saved_cookies=True 시 크롬 종료로 사라진 세션 쿠키(expires=-1, 네이버 '로그인 상태 유지' 미체크 등)를
    auth_data/*_cookies.json에서 자동 복원해 통합 로그인과 개별 업로더 간 세션을 100% 일치시킴."""
    wait_chrome_profile_unlock(timeout_sec=3.5)
    launch_args = _sanitize_chromium_args(args)

    kwargs = {
        "user_data_dir": get_chrome_profile_dir(),
        "headless": headless,
        "args": launch_args,
        "chromium_sandbox": True,
        "ignore_default_args": list(CHROME_DISALLOWED_SANDBOX_FLAGS) + ["--enable-automation"],
    }
    if locale:
        kwargs["locale"] = locale
    if viewport is not None:
        kwargs["viewport"] = viewport
    else:
        kwargs["no_viewport"] = True
    if record_video_dir:
        kwargs["record_video_dir"] = record_video_dir
        if record_video_size:
            kwargs["record_video_size"] = record_video_size

    try:
        ctx = playwright_obj.chromium.launch_persistent_context(channel="chrome", **kwargs)
    except Exception as e:
        print(f"ℹ️ [브라우저] Chrome 채널 영구 프로필 실행 불가({e}) → 기본 Chromium으로 자동 전환합니다.", flush=True)
        ctx = playwright_obj.chromium.launch_persistent_context(**kwargs)
    if restore_saved_cookies:
        try:
            restore_missing_cookies_to_context(ctx)
        except Exception:
            pass
    try:
        attach_diagnostics_tracker(ctx)
    except Exception:
        pass
    return ctx


PERSISTENT_COOKIE_RULES = (
    ("naver_cookies.json", ("naver.com",), {"nid_aut", "nid_ses"}),
    ("tiktok_cookies.json", ("tiktok.com",), {"sessionid", "sessionid_ss", "sid_tt", "uid_tt", "uid_tt_ss", "sid_guard"}),
    ("instagram_cookies.json", ("instagram.com",), {"sessionid", "ds_user_id"}),
    ("pinterest_cookies.json", ("pinterest.com",), {"_pinterest_sess", "_auth"}),
    ("facebook_cookies.json", ("facebook.com",), {"c_user", "xs"}),
)


def _domain_matches(cookie_domain, target_domains):
    dom = (cookie_domain or "").lstrip(".").lower()
    if not dom:
        return False
    for td in target_domains:
        t = td.lstrip(".").lower()
        if dom == t or dom.endswith("." + t):
            return True
    return False


def _is_cookie_active(cookie_obj, now_ts=None):
    """쿠키 값이 비어있지 않고 만료되지 않았는지 판별 (세션 쿠키 expires<=0은 유효로 간주)"""
    if not isinstance(cookie_obj, dict):
        return False
    val = str(cookie_obj.get("value") or "").strip()
    if not val:
        return False
    exp = cookie_obj.get("expires")
    if exp is not None:
        try:
            exp_f = float(exp)
            if exp_f > 0 and exp_f < (now_ts if now_ts is not None else time.time()):
                return False
        except Exception:
            pass
    return True


def _has_logged_in_session_cookie(filename, matched_cookies, session_names, auth_verified=False):
    """각 플랫폼의 비로그인 방문자 쿠키를 제외하고 실제 로그인 인증 쿠키·세션 토큰 보유 여부만 정밀 판별"""
    if not matched_cookies:
        return False

    now_ts = time.time()
    active_by_name = {}
    for c in matched_cookies:
        if not _is_cookie_active(c, now_ts=now_ts):
            continue
        cname = (c.get("name") or "").strip().lower()
        cval = str(c.get("value") or "").strip()
        cdom = (c.get("domain") or "").lstrip(".").lower()
        if cname:
            active_by_name.setdefault(cname, []).append((cval, cdom))

    if not active_by_name:
        return False

    # 1) 네이버 블로그/클립: NID_AUT + NID_SES 모두 존재해야 실제 로그인 세션
    if filename == "naver_cookies.json":
        has_aut = any(len(v) >= 8 for v, _ in active_by_name.get("nid_aut", []))
        has_ses = any(len(v) >= 8 for v, _ in active_by_name.get("nid_ses", []))
        return has_aut and has_ses

    # 2) 인스타그램: sessionid(>=10) + ds_user_id(숫자) 모두 존재 (방문자 csrftoken/mid/ig_did만 있으면 False)
    if filename == "instagram_cookies.json":
        has_sid = any(len(v) >= 10 for v, _ in active_by_name.get("sessionid", []))
        has_uid = any(v.isdigit() and len(v) >= 3 for v, _ in active_by_name.get("ds_user_id", []))
        return has_sid and has_uid

    # 3) 틱톡: 세션 쿠키(sessionid/sessionid_ss/sid_tt) + 계정 식별 쿠키(uid_tt/uid_tt_ss/sid_guard) 모두 존재
    if filename == "tiktok_cookies.json":
        has_sid = any(
            len(v) >= 10
            for key in ("sessionid", "sessionid_ss", "sid_tt")
            for v, _ in active_by_name.get(key, [])
        )
        has_uid = any(
            len(v) >= 5
            for key in ("uid_tt", "uid_tt_ss", "sid_guard")
            for v, _ in active_by_name.get(key, [])
        )
        return has_sid and has_uid

    # 5) 핀터레스트: _auth == "1" 이고 _pinterest_sess(>=16) 모두 존재 (_auth == "0"이면 비로그인)
    if filename == "pinterest_cookies.json":
        auth_vals = [v for v, _ in active_by_name.get("_auth", [])]
        if "0" in auth_vals and "1" not in auth_vals:
            return False
        has_auth1 = "1" in auth_vals
        has_sess = any(len(v) >= 16 for v, _ in active_by_name.get("_pinterest_sess", []))
        return has_auth1 and has_sess

    # 6) 페이스북(개인/매장 공용): c_user(숫자 UID) + xs(>=10) 모두 존재해야 실제 로그인 세션
    if filename == "facebook_cookies.json":
        has_cuser = any(v.isdigit() and len(v) >= 4 for v, _ in active_by_name.get("c_user", []))
        has_xs = any(len(v) >= 10 for v, _ in active_by_name.get("xs", []))
        return has_cuser and has_xs

    for cname in session_names:
        if active_by_name.get(cname):
            return True
    return False


def check_cookie_login_redirect(filename, path, timeout=3.5):
    """저장된 쿠키로 보호 URL에 HTTP 요청을 보내 로그인 페이지로 리다이렉트되는지 1회 정밀 확인.
    네트워크 불가·오류 시 None 반환(기존 쿠키 판정 유지), 로그인 페이지 리다이렉트 감지 시 False, 통과 시 True."""
    import urllib.request
    import urllib.error

    check_specs = {
        "naver_cookies.json": (
            "https://blog.naver.com/GoBlogWrite.naver",
            ("nid.naver.com/nidlogin", "nidlogin.login"),
        ),
    }
    spec = check_specs.get(filename)
    if not spec or not path or not os.path.exists(path):
        return None
    target_url, login_markers = spec
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        cookies = data.get("cookies") or []
        now_ts = time.time()
        pairs = []
        for c in cookies:
            if not _is_cookie_active(c, now_ts=now_ts):
                continue
            name = (c.get("name") or "").strip()
            val = str(c.get("value") or "").strip()
            if name and val:
                pairs.append(f"{name}={val}")
        if not pairs:
            return False

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        opener = urllib.request.build_opener(_NoRedirect())
        req = urllib.request.Request(
            target_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                "Cookie": "; ".join(pairs),
            },
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                final_url = (resp.geturl() or "").lower()
                if any(mk in final_url for mk in login_markers):
                    return False
                body_head = resp.read(4096).decode("utf-8", errors="ignore").lower()
                if filename == "naver_cookies.json" and "nidlogin" in body_head:
                    return False
                return True
        except urllib.error.HTTPError as he:
            if he.code in (301, 302, 303, 307, 308):
                loc = (he.headers.get("Location") or "").lower()
                if any(mk in loc for mk in login_markers):
                    return False
                return True
            if he.code in (401, 403):
                return False
            return None
    except Exception:
        return None


def is_platform_cookie_authenticated(filename, path, auto_clean=False):
    """저장된 플랫폼 쿠키 JSON 파일이 단순 방문자 쿠키가 아닌 실제 로그인 인증 세션을 보유하고 있는지 정밀 검사"""
    if not path or not os.path.exists(path):
        return False
    try:
        if os.path.getsize(path) <= 10:
            raise ValueError("cookie file is empty")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("cookie root is not dict")
        cookies = data.get("cookies")
        if not isinstance(cookies, list) or not cookies:
            return False
        auth_verified = bool(data.get("auth_verified", False))
        rule = next((r for r in PERSISTENT_COOKIE_RULES if r[0] == filename), None)
        if not rule:
            return len(cookies) > 0
        _, domains, session_names = rule
        matched = [c for c in cookies if _domain_matches(c.get("domain"), domains)]
        return _has_logged_in_session_cookie(filename, matched, session_names, auth_verified=auth_verified)
    except Exception:
        if auto_clean:
            try:
                os.remove(path)
            except Exception:
                pass
        return False


def sync_cookies_from_persistent_context(context, verified_platforms=None, checked_filenames=None):
    """열려 있는 persistent context에서 플랫폼별 실제 로그인 인증 쿠키만 추출해 auth_data/<플랫폼>_cookies.json에 원자 저장.
    비로그인 방문자 쿠키만 있는 경우 가짜 쿠키를 저장하지 않으며, checked_filenames 대상 중 비로그인 상태면 기존 잔여 파일도 정리."""
    if context is None:
        return []
    try:
        all_cookies = context.cookies()
    except Exception:
        return []
    if not isinstance(all_cookies, list):
        return []

    # 페이스북이 accountscenter.facebook.com 등 메타 하위 도메인에 머무르더라도
    # facebook.com 도메인 계열 핵심 쿠키(c_user, xs)가 누락되지 않도록 URL 지정 조회를 병합
    try:
        fb_extra = context.cookies([
            "https://www.facebook.com/",
            "https://business.facebook.com/",
            "https://accountscenter.facebook.com/",
        ]) or []
        if fb_extra:
            seen_keys = {
                (
                    (c.get("name") or "").strip().lower(),
                    (c.get("domain") or "").lstrip(".").lower(),
                    (c.get("path") or "/").strip(),
                )
                for c in all_cookies
                if isinstance(c, dict)
            }
            for c in fb_extra:
                if not isinstance(c, dict):
                    continue
                ck = (
                    (c.get("name") or "").strip().lower(),
                    (c.get("domain") or "").lstrip(".").lower(),
                    (c.get("path") or "/").strip(),
                )
                if ck not in seen_keys:
                    seen_keys.add(ck)
                    all_cookies.append(c)
    except Exception:
        pass

    verified_set = set(verified_platforms or ())
    checked_set = set(checked_filenames or ())
    synced = []

    for filename, domains, session_names in PERSISTENT_COOKIE_RULES:
        matched = [c for c in all_cookies if _domain_matches(c.get("domain"), domains)]
        is_verified = filename in verified_set
        is_logged_in = _has_logged_in_session_cookie(filename, matched, session_names, auth_verified=is_verified)
        dst_path = get_auth_file(filename)

        if not is_logged_in:
            # 이번에 직접 점검한 플랫폼인데 비로그인 상태라면 가짜/만료 쿠키 파일이 남아 초록불이 뜨지 않도록 정리
            if filename in checked_set and os.path.exists(dst_path):
                try:
                    os.remove(dst_path)
                except Exception:
                    pass
            continue

        tmp_path = f"{dst_path}.tmp"
        payload = {"cookies": matched, "origins": []}
        if is_verified:
            payload["auth_verified"] = True
            payload["verified_at"] = int(time.time())
        try:
            os.makedirs(os.path.dirname(os.path.abspath(dst_path)), exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            if is_valid_cookie_file(tmp_path, auto_clean=False):
                os.replace(tmp_path, dst_path)
                synced.append(filename)
            elif os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
    return synced


def _sanitize_cookie_for_playwright(c):
    """auth_data/*_cookies.json 항목을 Playwright context.add_cookies() 호환 dict로 정규화"""
    if not isinstance(c, dict):
        return None
    name = str(c.get("name") or "").strip()
    value = str(c.get("value") or "")
    domain = str(c.get("domain") or "").strip()
    path = str(c.get("path") or "/").strip() or "/"
    if not name or not value or not domain:
        return None
    item = {
        "name": name,
        "value": value,
        "domain": domain,
        "path": path,
        "httpOnly": bool(c.get("httpOnly", False)),
        "secure": bool(c.get("secure", False)),
    }
    exp = c.get("expires")
    if exp is not None:
        try:
            exp_f = float(exp)
            if exp_f > 0:
                item["expires"] = exp_f
        except Exception:
            pass
    same_site = str(c.get("sameSite") or "").strip()
    if same_site in ("Strict", "Lax", "None"):
        item["sameSite"] = same_site
    return item


def has_valid_facebook_auth_cookies(context, live_cookies=None):
    """영구 크롬 프로필 컨텍스트 전체에서 facebook.com 도메인 계열 핵심 인증 쿠키(c_user, xs)가
    유효하게 존재하는지 확인 (accountscenter.facebook.com 등 메타 하위 도메인 체류 시에도 누락 방지)."""
    if context is None and live_cookies is None:
        return False
    cookies = list(live_cookies) if live_cookies is not None else []
    if context is not None and not cookies:
        try:
            cookies = list(context.cookies() or [])
        except Exception:
            cookies = []
        try:
            fb_extra = context.cookies([
                "https://www.facebook.com/",
                "https://business.facebook.com/",
                "https://accountscenter.facebook.com/",
            ]) or []
            if fb_extra:
                cookies.extend(fb_extra)
        except Exception:
            pass
    matched = [c for c in cookies if isinstance(c, dict) and _domain_matches(c.get("domain"), ("facebook.com",))]
    return _has_logged_in_session_cookie("facebook_cookies.json", matched, {"c_user", "xs"})


def has_valid_naver_auth_cookies(context, live_cookies=None):
    """영구 크롬 프로필 컨텍스트 안에 네이버 핵심 인증 쿠키(NID_AUT, NID_SES)가 모두 유효하게 존재하는지 엄격 확인."""
    if context is None and live_cookies is None:
        return False
    cookies = list(live_cookies) if live_cookies is not None else []
    if not cookies and context is not None:
        try:
            cookies = context.cookies(["https://www.naver.com", "https://blog.naver.com", "https://clipcreators.naver.com"]) or []
        except Exception:
            try:
                cookies = context.cookies() or []
            except Exception:
                cookies = []
    naver_live = [c for c in cookies if _domain_matches(c.get("domain"), ("naver.com",))]
    if not naver_live and context is not None:
        try:
            naver_live = context.cookies(["https://www.naver.com", "https://blog.naver.com", "https://clipcreators.naver.com"]) or []
        except Exception:
            naver_live = []
    return _has_logged_in_session_cookie("naver_cookies.json", naver_live, {"nid_aut", "nid_ses"}, auth_verified=False)


def restore_missing_cookies_to_context(context):
    """영구 크롬 프로필(auth_data/chrome_profile)에서 창 종료로 유실된 세션 쿠키(예: 네이버 '로그인 상태 유지'
    미체크 시 발급되는 expires=-1 쿠키)를 auth_data/*_cookies.json에서 최소 범위로 자동 복원.
    - 네이버는 컨텍스트 안에 NID_AUT, NID_SES가 이미 모두 유효하면 절대 덮어쓰지 않고 즉시 건너뜀
    - 누락된 경우에도 이미 살아 있는 쿠키는 덮어쓰지 않고 누락된 쿠키만 보충해 불필요한 새 세션 갱신을 방지"""
    if context is None:
        return []
    try:
        live_cookies = context.cookies() or []
    except Exception:
        live_cookies = []
    now_ts = time.time()
    restored_files = []

    for filename, domains, session_names in PERSISTENT_COOKIE_RULES:
        live_matched = [c for c in live_cookies if _domain_matches(c.get("domain"), domains)]
        if filename == "naver_cookies.json":
            if has_valid_naver_auth_cookies(context, live_cookies=live_matched):
                continue
        elif _has_logged_in_session_cookie(filename, live_matched, session_names, auth_verified=False):
            continue
        cpath = get_auth_file(filename)
        if not is_platform_cookie_authenticated(filename, cpath, auto_clean=False):
            continue
        try:
            with open(cpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            saved_cookies = data.get("cookies") if isinstance(data, dict) else None
            if not isinstance(saved_cookies, list) or not saved_cookies:
                continue

            # 이미 컨텍스트에 유효하게 존재하는 (name, domain) 쿠키는 덮어쓰지 않음
            existing_live_keys = {
                (str(c.get("name") or "").strip().lower(), str(c.get("domain") or "").lstrip(".").lower())
                for c in live_matched
                if _is_cookie_active(c, now_ts=now_ts)
            }
            existing_live_names = {k[0] for k in existing_live_keys}

            to_add = []
            for c in saved_cookies:
                if not _domain_matches(c.get("domain"), domains):
                    continue
                if not _is_cookie_active(c, now_ts=now_ts):
                    continue
                cname_low = str(c.get("name") or "").strip().lower()
                cdom_low = str(c.get("domain") or "").lstrip(".").lower()
                if filename == "naver_cookies.json":
                    # 네이버는 누락된 핵심 인증 쿠키(NID_AUT/NID_SES) 및 컨텍스트에 없는 쿠키만 최소 복원
                    if cname_low in existing_live_names:
                        continue
                    if existing_live_names and cname_low not in session_names:
                        continue
                elif (cname_low, cdom_low) in existing_live_keys:
                    continue
                clean_c = _sanitize_cookie_for_playwright(c)
                if clean_c:
                    to_add.append(clean_c)
            if to_add:
                context.add_cookies(to_add)
                restored_files.append(filename)
                print(f"🔄 [세션 복원] auth_data/{filename}의 누락된 로그인 쿠키({len(to_add)}개)만 최소 복원했습니다.", flush=True)
        except Exception:
            pass
    return restored_files


def get_blackbox_dir(mode="upload"):
    """통합 블랙박스·진단 폴더(blackbox/) 경로 반환 및 자동 생성"""
    path = os.path.join(get_base_dir(), "blackbox")
    os.makedirs(path, exist_ok=True)
    return path


def get_blackbox_login_dir():
    """기존 호환 래퍼: 통합 blackbox/ 폴더 경로 반환 (로그인 창은 보안상 녹화 제외)"""
    return get_blackbox_dir("login")


def get_blackbox_upload_dir():
    """기존 호환 래퍼: 통합 blackbox/ 폴더 경로 반환"""
    return get_blackbox_dir("upload")


def format_blackbox_filename(kind="upload", ext="mp4", dt=None, is_report=False):
    """고정 파일명 반환 (매 실행 시 최신 파일로 덮어쓰기).
    - 영상: upload.mp4 / test.mp4
    - 리포트: report_login.md / report_upload.md / report_test.md
    - 스샷/로그: login.png / upload.png / test.png"""
    kind_norm = str(kind or "upload").strip().lower()
    if kind_norm not in ("login", "upload", "test"):
        kind_norm = "upload"
    if is_report:
        return f"report_{kind_norm}.md"
    clean_ext = str(ext or "mp4").strip().lstrip(".").lower() or "mp4"
    return f"{kind_norm}.{clean_ext}"


def migrate_legacy_auth_files():
    """루트에 남아 있는 기존 쿠키·토큰·개인설정 파일을 auth_data/로 안전 자동 이관"""
    base_dir = get_base_dir()
    auth_dir = get_auth_dir()
    candidates = [os.path.join(base_dir, fn) for fn in LEGACY_AUTH_EXACT_FILES]
    candidates.extend(glob.glob(os.path.join(base_dir, "*_cookies.json")))

    moved = []
    for src in candidates:
        if not os.path.isfile(src):
            continue
        fname = os.path.basename(src)
        dst = os.path.join(auth_dir, fname)
        try:
            if not os.path.exists(dst):
                shutil.move(src, dst)
                moved.append(fname)
            else:
                # auth_data 쪽이 비어 있거나 루트 파일이 더 최신이면 안전하게 갱신
                src_size = os.path.getsize(src)
                dst_size = os.path.getsize(dst)
                if (dst_size <= 10 and src_size > 10) or (src_size > 10 and os.path.getmtime(src) > os.path.getmtime(dst)):
                    shutil.move(src, dst)
                    moved.append(fname)
                else:
                    os.remove(src)
        except Exception:
            pass
    return moved


def get_auth_file(filename):
    """auth_data/<filename> 경로 반환 (루트에 구버전 파일이 있으면 자동 이관)"""
    auth_dir = get_auth_dir()
    dst = os.path.join(auth_dir, filename)
    legacy_src = os.path.join(get_base_dir(), filename)
    if os.path.isfile(legacy_src):
        try:
            if not os.path.exists(dst):
                shutil.move(legacy_src, dst)
            else:
                src_size = os.path.getsize(legacy_src)
                dst_size = os.path.getsize(dst)
                if (dst_size <= 10 and src_size > 10) or (src_size > 10 and os.path.getmtime(legacy_src) > os.path.getmtime(dst)):
                    shutil.move(legacy_src, dst)
                else:
                    os.remove(legacy_src)
        except Exception:
            pass
    return dst


def _resolve_blackbox_mode(mode=None, login_only=False):
    if mode is not None and str(mode).strip():
        return "login" if str(mode).strip().lower() == "login" else "upload"
    return "login" if login_only else "upload"


def get_blackbox_path(platform_name, mode=None, login_only=False):
    """통합 blackbox/ 저장 경로 반환 (보안상 로그인 모드는 녹화 제외)"""
    resolved_mode = _resolve_blackbox_mode(mode=mode, login_only=login_only)
    if resolved_mode == "login":
        return ""
    return os.path.join(get_blackbox_dir(), format_blackbox_filename("upload", "webm"))


def create_blackbox_record_dir(platform_name, mode=None, login_only=False):
    """실행 단위 블랙박스 임시 녹화 폴더(blackbox/_tmp/_rec_<플랫폼>_upload_<ts>) 생성.
    보안상 로그인 모드(login_only=True / mode='login')는 녹화하지 않고 None 반환."""
    resolved_mode = _resolve_blackbox_mode(mode=mode, login_only=login_only)
    if resolved_mode == "login":
        return None
    tmp_root = os.path.join(get_blackbox_dir(), "_tmp")
    os.makedirs(tmp_root, exist_ok=True)
    rec_dir = os.path.join(tmp_root, f"_rec_{platform_name}_{resolved_mode}_{int(time.time() * 1000)}")
    os.makedirs(rec_dir, exist_ok=True)
    return rec_dir


def is_any_locator_visible(page, selector):
    """셀렉터에 매칭되는 요소 중 실제로 화면에 보이는(visible) 요소가 하나라도 있으면 True.
    브라우저/페이지 닫힘 예외는 상위로 즉시 전파해 대기 루프를 빠르게 종료."""
    if _is_page_closed_safely(page):
        raise RuntimeError("Target page, context or browser has been closed")
    try:
        loc = page.locator(selector)
        cnt = loc.count()
        for i in range(min(cnt, 10)):
            try:
                if loc.nth(i).is_visible():
                    return True
            except Exception as e:
                if is_target_closed_error(e):
                    raise
    except Exception as e:
        if is_target_closed_error(e):
            raise
    return False


def save_storage_state_safely(context, cookies_path, platform_label="", mark_verified=False):
    """storage_state를 임시 파일에 먼저 저장·검증한 뒤 원자적으로 교체해 쿠키 손상 및 예외 중단 방지"""
    if not context or not cookies_path:
        return False
    label = f"[{platform_label}] " if platform_label else ""
    tmp_path = f"{cookies_path}.tmp"
    try:
        os.makedirs(os.path.dirname(os.path.abspath(cookies_path)), exist_ok=True)
        context.storage_state(path=tmp_path)
        if mark_verified and os.path.exists(tmp_path):
            try:
                with open(tmp_path, "r", encoding="utf-8") as rf:
                    sdata = json.load(rf)
                if isinstance(sdata, dict):
                    sdata["auth_verified"] = True
                    sdata["verified_at"] = int(time.time())
                    with open(tmp_path, "w", encoding="utf-8") as wf:
                        json.dump(sdata, wf, ensure_ascii=False, indent=2)
            except Exception:
                pass
        if is_valid_cookie_file(tmp_path, auto_clean=False):
            os.replace(tmp_path, cookies_path)
            return True
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        print(f"⚠️ {label}저장된 쿠키 데이터가 비어 있어 기존 쿠키를 유지합니다.", flush=True)
        return False
    except Exception as e:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        print(f"⚠️ {label}쿠키(storage_state) 저장 중 예외 발생(세션 정리 계속): {e}", flush=True)
        return False


def is_target_closed_error(exc):
    """Playwright 브라우저/컨텍스트/페이지 닫힘 예외 여부 판별"""
    s = str(exc or "").lower()
    return any(
        kw in s
        for kw in (
            "target page, context or browser has been closed",
            "target closed",
            "browser has been closed",
            "context has been closed",
            "page has been closed",
            "connection closed",
            "target crashed",
            "frame was detached",
        )
    )


def _is_page_closed_safely(page):
    """페이지 또는 브라우저 연결이 이미 닫혔는지 안전하게 판별"""
    if page is None:
        return True
    try:
        if page.is_closed():
            return True
    except Exception:
        return True
    try:
        ctx = page.context
        if ctx is not None and getattr(ctx, "browser", None) is not None:
            if not ctx.browser.is_connected():
                return True
    except Exception:
        return True
    return False


def _sleep_interruptible(seconds, page=None, stop_checker=None, slice_sec=0.25):
    """중지 요청(stop_checker) 또는 브라우저 창 닫힘을 0.25초 단위로 감지하는 분할 대기.
    반환값: 'stopped' | 'closed' | 'ok'"""
    end_ts = time.time() + max(0.0, float(seconds))
    while True:
        if stop_checker is not None:
            try:
                if stop_checker():
                    return "stopped"
            except Exception:
                pass
        if page is not None and _is_page_closed_safely(page):
            return "closed"
        rem = end_ts - time.time()
        if rem <= 0:
            return "ok"
        time.sleep(min(slice_sec, rem))


def detect_two_factor_auth(page):
    """2단계 인증 / 보안 확인 / 인증번호 입력 / 기기 등록 화면 감지. 감지 시 사유 문자열 반환, 아니면 None."""
    pages_to_check = []
    if page is not None:
        pages_to_check.append(page)
        try:
            ctx = page.context
            if ctx is not None:
                for p in ctx.pages:
                    if p is not page and not _is_page_closed_safely(p):
                        pages_to_check.append(p)
        except Exception:
            pass

    url_keywords = (
        "two_factor",
        "two-factor",
        "/2fa",
        "/mfa",
        "/otp",
        "deviceconfirm",
        "device_confirm",
        "challenge",
        "checkpoint",
        "signin/v2/challenge",
        "verify",
        "verification",
        "security_check",
    )
    input_sels = (
        'input[autocomplete="one-time-code"], '
        'input[name*="otp" i], '
        'input[name*="totp" i], '
        'input[name*="verification" i], '
        'input[placeholder*="인증번호"], '
        'input[placeholder*="인증 코드"], '
        'input[placeholder*="보안 코드"], '
        'input[placeholder*="verification code" i], '
        'input[placeholder*="security code" i], '
        'input[placeholder*="6-digit" i]'
    )
    text_sels = (
        ':text("2단계 인증"), '
        ':text("2차 인증"), '
        ':text("인증번호를 입력"), '
        ':text("인증번호 입력"), '
        ':text("인증 코드를 입력"), '
        ':text("보안 코드를 입력"), '
        ':text("새로운 환경에서 로그인"), '
        ':text("기기 등록"), '
        ':text("휴대폰 인증"), '
        ':text("본인 확인"), '
        ':text("Two-factor"), '
        ':text("2-Step Verification"), '
        ':text("Enter the code"), '
        ':text("Verification code"), '
        ':text("Security check"), '
        ':text("Verify it\'s you")'
    )

    for pg in pages_to_check:
        if _is_page_closed_safely(pg):
            continue
        try:
            cur_url = (pg.url or "").lower()
            is_google_pwd_step = ("accounts.google.com" in cur_url and "/challenge/pwd" in cur_url)
            if not is_google_pwd_step:
                for kw in url_keywords:
                    if kw in cur_url:
                        return f"보안/2단계 인증 경로({kw})"
            if is_any_locator_visible(pg, input_sels):
                return "인증번호/보안코드 입력창"
            if not is_google_pwd_step and is_any_locator_visible(pg, text_sels):
                return "2단계 인증/보안 확인 안내"
        except Exception as e:
            if pg is page and is_target_closed_error(e):
                raise
    return None


def wait_for_manual_login(
    page,
    platform_label,
    is_logged_in_fn,
    timeout_sec=180,
    poll_interval=2.0,
    settle_sec=2.5,
    on_tick=None,
    stop_checker=None,
):
    """열린 전용 크롬에서 2단계 인증 안내 + 수동 로그인 완료 대기 + stop_checker/창 닫힘 즉시 감지."""
    def _stopped():
        if stop_checker is None:
            return False
        try:
            return bool(stop_checker())
        except Exception:
            return False

    if _stopped():
        msg = "작업 중지 요청을 감지해 로그인 대기를 즉시 종료합니다."
        print(f"🛑 [{platform_label}] {msg}", flush=True)
        raise InterruptedError(f"{platform_label} {msg}")

    if _is_page_closed_safely(page):
        msg = "브라우저 창이 닫혀 로그인 대기를 즉시 종료합니다."
        print(f"🛑 [{platform_label}] {msg}", flush=True)
        raise RuntimeError(f"{platform_label} {msg}")

    effective_timeout = float(timeout_sec)
    naver_keep_tip = " (💡 네이버 로그인 시 반드시 '로그인 상태 유지'를 체크해 주세요!)" if "네이버" in str(platform_label or "") else ""
    print(
        f"🔑 [{platform_label}] 로그인이 필요합니다. 열린 크롬 창에서 직접 로그인을 완료해 주세요 (최대 {int(effective_timeout)}초 대기)...{naver_keep_tip}",
        flush=True,
    )
    start_ts = time.time()
    last_log_ts = start_ts
    last_2fa_log_ts = 0.0
    twofa_announced = False
    tick_idx = 0

    while True:
        elapsed = time.time() - start_ts

        if _stopped():
            msg = f"작업 중지 요청을 감지해 로그인 대기를 즉시 종료합니다 ({int(elapsed)}초 경과)."
            print(f"🛑 [{platform_label}] {msg}", flush=True)
            raise InterruptedError(f"{platform_label} {msg}")

        if _is_page_closed_safely(page):
            msg = f"로그인 대기 중 브라우저 창이 닫혀 즉시 종료합니다 ({int(elapsed)}초 경과)."
            print(f"🛑 [{platform_label}] {msg}", flush=True)
            raise RuntimeError(f"{platform_label} {msg}")

        if on_tick is not None:
            try:
                on_tick(page, tick_idx, elapsed)
            except Exception as tick_err:
                if _stopped():
                    msg = f"작업 중지 요청을 감지해 로그인 대기를 즉시 종료합니다 ({int(elapsed)}초 경과)."
                    print(f"🛑 [{platform_label}] {msg}", flush=True)
                    raise InterruptedError(f"{platform_label} {msg}") from tick_err
                if is_target_closed_error(tick_err) or _is_page_closed_safely(page):
                    msg = f"로그인 대기 중 브라우저 창이 닫혀 즉시 종료합니다 ({int(elapsed)}초 경과)."
                    print(f"🛑 [{platform_label}] {msg}", flush=True)
                    raise RuntimeError(f"{platform_label} {msg}") from tick_err

        if _stopped():
            msg = f"작업 중지 요청을 감지해 로그인 대기를 즉시 종료합니다 ({int(elapsed)}초 경과)."
            print(f"🛑 [{platform_label}] {msg}", flush=True)
            raise InterruptedError(f"{platform_label} {msg}")

        if _is_page_closed_safely(page):
            msg = f"로그인 대기 중 브라우저 창이 닫혀 즉시 종료합니다 ({int(elapsed)}초 경과)."
            print(f"🛑 [{platform_label}] {msg}", flush=True)
            raise RuntimeError(f"{platform_label} {msg}")

        # 2단계 인증 / 보안 확인 감지 시 실시간 안내 및 충분한 대기 시간 확보(최대 300초)
        try:
            twofa_reason = detect_two_factor_auth(page)
        except Exception as tfa_err:
            if is_target_closed_error(tfa_err) or _is_page_closed_safely(page):
                msg = f"로그인 대기 중 브라우저 창이 닫혀 즉시 종료합니다 ({int(elapsed)}초 경과)."
                print(f"🛑 [{platform_label}] {msg}", flush=True)
                raise RuntimeError(f"{platform_label} {msg}") from tfa_err
            twofa_reason = None

        if twofa_reason:
            if effective_timeout < 300.0 and (effective_timeout - elapsed) < 120.0:
                effective_timeout = min(300.0, elapsed + 120.0)
            now_ts = time.time()
            if (not twofa_announced) or (now_ts - last_2fa_log_ts >= 28.0):
                twofa_announced = True
                last_2fa_log_ts = now_ts
                last_log_ts = now_ts
                print(
                    f"🔐 [{platform_label}] 2단계 인증/보안 확인이 감지되었습니다({twofa_reason}). 열린 크롬 창에서 직접 인증을 완료해 주세요! (최대 {int(effective_timeout)}초 대기)",
                    flush=True,
                )

        try:
            logged_in = bool(is_logged_in_fn(page))
        except Exception as e:
            if _stopped():
                msg = f"작업 중지 요청을 감지해 로그인 대기를 즉시 종료합니다 ({int(elapsed)}초 경과)."
                print(f"🛑 [{platform_label}] {msg}", flush=True)
                raise InterruptedError(f"{platform_label} {msg}") from e
            if is_target_closed_error(e) or _is_page_closed_safely(page):
                msg = f"로그인 대기 중 브라우저 창이 닫혀 즉시 종료합니다 ({int(elapsed)}초 경과)."
                print(f"🛑 [{platform_label}] {msg}", flush=True)
                raise RuntimeError(f"{platform_label} {msg}") from e
            logged_in = False

        if logged_in:
            print(f"✅ [{platform_label}] 로그인 완료 감지! 세션 안정화 후 계속 진행합니다.", flush=True)
            st = _sleep_interruptible(settle_sec, page=page, stop_checker=stop_checker)
            if st == "stopped":
                raise InterruptedError(f"{platform_label} 작업 중지 요청")
            return True

        if elapsed >= effective_timeout:
            msg = f"로그인 대기 시간 초과({int(effective_timeout)}초)로 중단되었습니다."
            print(f"⏱️ [{platform_label}] {msg}", flush=True)
            raise TimeoutError(f"{platform_label} {msg}")

        if time.time() - last_log_ts >= 14.0 and not _stopped() and not _is_page_closed_safely(page):
            print(
                f"⏳ [{platform_label}] 로그인 대기 중... 열린 크롬 창에서 로그인을 완료해 주세요 ({int(elapsed)}초 / {int(effective_timeout)}초)",
                flush=True,
            )
            last_log_ts = time.time()

        tick_idx += 1
        sleep_res = _sleep_interruptible(poll_interval, page=page, stop_checker=stop_checker)
        if sleep_res == "stopped":
            msg = f"작업 중지 요청을 감지해 로그인 대기를 즉시 종료합니다 ({int(time.time() - start_ts)}초 경과)."
            print(f"🛑 [{platform_label}] {msg}", flush=True)
            raise InterruptedError(f"{platform_label} {msg}")
        if sleep_res == "closed":
            msg = f"로그인 대기 중 브라우저 창이 닫혀 즉시 종료합니다 ({int(time.time() - start_ts)}초 경과)."
            print(f"🛑 [{platform_label}] {msg}", flush=True)
            raise RuntimeError(f"{platform_label} {msg}")


_DIAG_LOCK = threading.Lock()
_ACTIVE_DIAG_PLATFORM = ""
_PLATFORM_DIAGNOSTICS = {}
_TEST_BLACKBOX_LOCK = threading.Lock()
_TEST_BLACKBOX_DIR = ""
_TEST_BLACKBOX_SEQ = 0
_TEST_BLACKBOX_KIND = "test"


def set_active_diagnostics_platform(platform_name=""):
    """현재 진행 중인 플랫폼명 지정 (실시간 URL·버튼 캐시 및 에러 진단 매핑용)"""
    global _ACTIVE_DIAG_PLATFORM
    with _DIAG_LOCK:
        _ACTIVE_DIAG_PLATFORM = str(platform_name or "").strip()


def clear_platform_diagnostics(platform_name=None):
    with _DIAG_LOCK:
        if platform_name is None:
            _PLATFORM_DIAGNOSTICS.clear()
        else:
            _PLATFORM_DIAGNOSTICS.pop(str(platform_name), None)


def capture_page_diagnostics(page):
    """열려 있는 Playwright page에서 현재 URL과 실제 표시 중인 주요 버튼·클릭 요소 텍스트 목록을 빠르게 수집"""
    info = {"url": "", "buttons": []}
    if page is None or _is_page_closed_safely(page):
        return info
    try:
        info["url"] = str(page.url or "").strip()
    except Exception:
        pass
    try:
        js = """() => {
            const sels = 'button, a, [role="button"], [role="tab"], input[type="submit"], input[type="button"]';
            const nodes = Array.from(document.querySelectorAll(sels));
            const out = [];
            const seen = new Set();
            for (const el of nodes) {
                const st = window.getComputedStyle(el);
                if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) continue;
                const r = el.getBoundingClientRect();
                if (!r || (r.width < 2 && r.height < 2)) continue;
                let txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || el.getAttribute('value') || el.getAttribute('title') || '').replace(/\\s+/g, ' ').trim();
                if (!txt) continue;
                if (txt.length > 60) txt = txt.slice(0, 60) + '…';
                const key = txt.toLowerCase();
                if (!seen.has(key)) {
                    seen.add(key);
                    out.push(txt);
                }
                if (out.length >= 45) break;
            }
            return out;
        }"""
        btns = page.evaluate(js)
        if isinstance(btns, list):
            info["buttons"] = [str(b).strip() for b in btns if str(b or "").strip()][:45]
    except Exception:
        pass
    return info


def attach_diagnostics_tracker(context, platform_name=""):
    """컨텍스트의 페이지 이동/로드 시점에 최신 URL과 표시 버튼 목록을 스레드 안전하게 캐시
    (강제 건너뛰기·브라우저 급종료 시에도 직전 페이지 URL/버튼 정보를 blackbox/report_*.md에 보존)"""
    if context is None:
        return

    def _update_cache(pg):
        try:
            with _DIAG_LOCK:
                target_p = str(platform_name or _ACTIVE_DIAG_PLATFORM or "").strip()
            if not target_p:
                return
            snap = capture_page_diagnostics(pg)
            if not snap.get("url") and not snap.get("buttons"):
                return
            with _DIAG_LOCK:
                cur = _PLATFORM_DIAGNOSTICS.setdefault(target_p, {})
                if snap.get("url"):
                    cur["url"] = snap["url"]
                if snap.get("buttons"):
                    cur["buttons"] = snap["buttons"]
                cur["captured_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass

    def _hook_page(pg):
        if pg is None:
            return
        try:
            pg.on("framenavigated", lambda frame: _update_cache(pg) if frame == pg.main_frame else None)
            pg.on("load", lambda *_: _update_cache(pg))
            pg.on("domcontentloaded", lambda *_: _update_cache(pg))
        except Exception:
            pass

    try:
        for existing_pg in list(context.pages):
            _hook_page(existing_pg)
        context.on("page", _hook_page)
    except Exception:
        pass


def record_platform_diagnostics(platform_name, page=None, exc=None, reason=""):
    """플랫폼 실패·건너뜀 시 URL, 파이썬 에러/Traceback, 화면 버튼 목록을 기록"""
    pname = str(platform_name or "").strip()
    if not pname:
        with _DIAG_LOCK:
            pname = _ACTIVE_DIAG_PLATFORM
    if not pname:
        return {}
    live_snap = capture_page_diagnostics(page) if page is not None else {"url": "", "buttons": []}
    tb_text = ""
    err_msg = ""
    if exc is not None:
        err_msg = f"{type(exc).__name__}: {exc}"
        tb_raw = traceback.format_exc()
        if tb_raw and "NoneType: None" not in tb_raw:
            tb_text = tb_raw.strip()
        else:
            tb_text = err_msg
    with _DIAG_LOCK:
        cur = dict(_PLATFORM_DIAGNOSTICS.get(pname) or {})
        if live_snap.get("url"):
            cur["url"] = live_snap["url"]
        if live_snap.get("buttons"):
            cur["buttons"] = live_snap["buttons"]
        if err_msg:
            cur["error"] = err_msg
        if tb_text:
            cur["traceback"] = tb_text
        if reason:
            cur["reason"] = str(reason)
        cur["captured_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _PLATFORM_DIAGNOSTICS[pname] = cur
        return dict(cur)


def get_platform_diagnostics(platform_name):
    with _DIAG_LOCK:
        return dict(_PLATFORM_DIAGNOSTICS.get(str(platform_name or "").strip()) or {})


DEFAULT_FORBIDDEN_PUBLISH_KEYWORDS = (
    "옵션",
    "options",
    "option",
    "취소",
    "cancel",
    "임시저장",
    "임시 저장",
    "draft",
    "닫기",
    "close",
)


def _store_platform_aim_result(platform_name, message, page_url=""):
    pname = str(platform_name or "").strip()
    if not pname:
        with _DIAG_LOCK:
            pname = _ACTIVE_DIAG_PLATFORM
    if not pname:
        return
    with _DIAG_LOCK:
        cur = dict(_PLATFORM_DIAGNOSTICS.get(pname) or {})
        cur["aim_result"] = str(message or "").strip()
        if page_url:
            cur["url"] = str(page_url).strip()
        cur["captured_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _PLATFORM_DIAGNOSTICS[pname] = cur


def verify_publish_button_aim(
    locator,
    expected_keywords=None,
    forbidden_keywords=None,
    platform_name="",
    highlight=True,
):
    """테스트 모드 전용 최종 게시 버튼 조준 검증 헬퍼 (버튼을 절대 클릭하지 않음).
    실업로드 시 누를 최종 버튼이 화면에 보이고 활성화되어 있으며 금지 키워드(옵션/취소 등)가 아닌지 검증하고,
    통과 시 0.5초간 빨간 테두리 하이라이트(블랙박스 녹화 확인용) 후 결과를 진단에 기록합니다."""
    label = str(platform_name or "").strip() or "플랫폼"
    page_url = ""
    try:
        if locator is not None and getattr(locator, "page", None) is not None:
            page_url = str(locator.page.url or "").strip()
    except Exception:
        page_url = ""

    def _fail(reason_msg, btn_text="", enabled=False):
        full_msg = f"조준 검증 실패 — {reason_msg}"
        _store_platform_aim_result(platform_name, full_msg, page_url=page_url)
        print(f"❌ [{label} 최종 게시 버튼 조준 검증 실패] {reason_msg}", flush=True)
        return {"ok": False, "text": btn_text, "enabled": enabled, "message": full_msg}

    if locator is None:
        return _fail("최종 게시 버튼을 찾지 못했습니다 (대상 요소 없음)")

    try:
        cnt = locator.count()
    except Exception as e:
        return _fail(f"최종 게시 버튼 조회 오류 ({e})")
    if cnt <= 0:
        return _fail("최종 게시 버튼이 DOM에 존재하지 않습니다")

    try:
        visible = locator.is_visible(timeout=2000)
    except Exception:
        visible = False
    if not visible:
        return _fail("최종 게시 버튼이 화면에 표시되지 않았습니다")

    btn_text = ""
    try:
        raw_txt = locator.inner_text(timeout=2000) or ""
        btn_text = re.sub(r"\s+", " ", raw_txt).strip()
    except Exception:
        btn_text = ""
    if not btn_text:
        try:
            raw_fb = locator.evaluate(
                """(el) => (
                    el.innerText || el.textContent || el.getAttribute('aria-label') || el.getAttribute('title') || el.value || ''
                ).trim()"""
            )
            btn_text = re.sub(r"\s+", " ", str(raw_fb or "")).strip()
        except Exception:
            btn_text = ""

    # 활성화(클릭 가능) 상태 정밀 확인
    enabled = True
    disable_reason = ""
    try:
        if locator.is_disabled():
            enabled = False
            disable_reason = "disabled 상태"
    except Exception:
        pass

    if enabled:
        try:
            state = locator.evaluate(
                """(el) => {
                    const cs = window.getComputedStyle(el);
                    const ariaDis = (el.getAttribute('aria-disabled') || '').toLowerCase();
                    const dataDis = (el.getAttribute('data-disabled') || '').toLowerCase();
                    const dataLoad = (el.getAttribute('data-loading') || '').toLowerCase();
                    const hasDisAttr = el.disabled === true || el.hasAttribute('disabled');
                    const anc = el.closest('[aria-disabled="true"], [disabled]');
                    const op = parseFloat(cs.opacity || '1');
                    return {
                        disabled: hasDisAttr || ariaDis === 'true' || dataDis === 'true' || dataLoad === 'true' || Boolean(anc),
                        pointerEvents: cs.pointerEvents || '',
                        opacity: Number.isNaN(op) ? 1 : op,
                        loading: dataLoad === 'true',
                    };
                }"""
            )
            if isinstance(state, dict):
                if state.get("loading"):
                    enabled = False
                    disable_reason = "로딩 중(data-loading=true)"
                elif state.get("disabled"):
                    enabled = False
                    disable_reason = "비활성화(disabled/aria-disabled)"
                elif str(state.get("pointerEvents") or "").lower() == "none":
                    enabled = False
                    disable_reason = "클릭 불가(pointer-events: none)"
                elif float(state.get("opacity", 1.0)) < 0.65:
                    enabled = False
                    disable_reason = f"반투명 비활성 상태(opacity={state.get('opacity')})"
        except Exception:
            try:
                if locator.get_attribute("disabled") is not None or (locator.get_attribute("aria-disabled") or "").lower() == "true":
                    enabled = False
                    disable_reason = "비활성화(disabled/aria-disabled)"
            except Exception:
                pass

    if not enabled:
        disp_txt = btn_text or "(텍스트 없음)"
        return _fail(f'버튼 "{disp_txt}" 비활성화 상태 ({disable_reason})', btn_text=btn_text, enabled=False)

    # 금지 키워드 검사 (예: "게시물 옵션", "취소", "임시저장" 등 오조준 차단)
    forbid_list = list(forbidden_keywords) if forbidden_keywords is not None else list(DEFAULT_FORBIDDEN_PUBLISH_KEYWORDS)
    txt_low = btn_text.lower()
    for fk in forbid_list:
        fk_s = str(fk or "").strip()
        if fk_s and fk_s.lower() in txt_low:
            return _fail(f'금지된 버튼 오인 감지: "{btn_text}" (금지 키워드: "{fk_s}")', btn_text=btn_text, enabled=True)

    # 기대 키워드 검사 (지정된 경우 최소 1개 이상 일치 필요)
    if expected_keywords:
        exp_clean = [str(k or "").strip() for k in expected_keywords if str(k or "").strip()]
        if exp_clean:
            if not btn_text:
                return _fail(f'버튼 텍스트가 비어 있습니다 (기대 키워드: {", ".join(exp_clean)})', btn_text="", enabled=True)
            if not any(k.lower() in txt_low for k in exp_clean):
                return _fail(
                    f'예상 게시 버튼과 불일치: "{btn_text}" (기대: {", ".join(exp_clean)})',
                    btn_text=btn_text,
                    enabled=True,
                )

    # 블랙박스 영상에서 육안 확인이 쉽도록 0.5초간 빨간 테두리 하이라이트 (클릭 절대 안 함)
    if highlight:
        try:
            locator.scroll_into_view_if_needed(timeout=2000)
        except Exception:
            pass
        try:
            prev_style = locator.evaluate(
                """(el) => {
                    const prev = { outline: el.style.outline || '', outlineOffset: el.style.outlineOffset || '' };
                    el.style.outline = '3px solid red';
                    el.style.outlineOffset = '2px';
                    return prev;
                }"""
            )
            time.sleep(0.5)
            locator.evaluate(
                """(el, prev) => {
                    if (!prev) return;
                    el.style.outline = prev.outline || '';
                    el.style.outlineOffset = prev.outlineOffset || '';
                }""",
                prev_style,
            )
        except Exception:
            pass

    disp_txt = btn_text or "(아이콘/submit 버튼)"
    ok_msg = f'조준 검증 통과 — 버튼: "{disp_txt}" (활성화됨)'
    _store_platform_aim_result(platform_name, ok_msg, page_url=page_url)
    print(f"🎯 [{label}] {ok_msg}", flush=True)
    return {"ok": True, "text": btn_text, "enabled": True, "message": ok_msg}


def set_blackbox_session_dir(dir_path="", session_kind="upload"):
    """업로드/테스트 실행 중 각 플랫폼 녹화 클립(.webm)을 1회 실행 임시 세션 폴더에 순차 수집하도록 지정"""
    global _TEST_BLACKBOX_DIR, _TEST_BLACKBOX_SEQ, _TEST_BLACKBOX_KIND
    with _TEST_BLACKBOX_LOCK:
        _TEST_BLACKBOX_DIR = str(dir_path or "").strip()
        _TEST_BLACKBOX_SEQ = 0
        _TEST_BLACKBOX_KIND = "test" if str(session_kind or "").strip().lower() == "test" else "upload"
        if _TEST_BLACKBOX_DIR:
            os.makedirs(_TEST_BLACKBOX_DIR, exist_ok=True)


def get_blackbox_session_dir():
    with _TEST_BLACKBOX_LOCK:
        return _TEST_BLACKBOX_DIR


def get_blackbox_session_kind():
    with _TEST_BLACKBOX_LOCK:
        return _TEST_BLACKBOX_KIND


def set_test_blackbox_dir(dir_path=""):
    """기존 호환 래퍼: 테스트 모드 녹화 세션 폴더 지정"""
    set_blackbox_session_dir(dir_path=dir_path, session_kind="test")


def get_test_blackbox_dir():
    return get_blackbox_session_dir()


def _next_test_blackbox_path(platform_name):
    global _TEST_BLACKBOX_SEQ
    with _TEST_BLACKBOX_LOCK:
        if not _TEST_BLACKBOX_DIR:
            return ""
        _TEST_BLACKBOX_SEQ += 1
        os.makedirs(_TEST_BLACKBOX_DIR, exist_ok=True)
        safe_name = re.sub(r"[^\w가-힣-]+", "_", str(platform_name or "clip"))
        return os.path.join(_TEST_BLACKBOX_DIR, f"{_TEST_BLACKBOX_SEQ:02d}_{safe_name}.webm")


BLACKBOX_PROTECTED_FILES = {
    "AI_RULES.md",
    "1-서버재시작.command",
    "2-코드추출기.command",
    "3-업데이트배포.command",
}


def is_blackbox_protected_file(filename):
    """blackbox/ 자동·수동 정리에서 절대 삭제하지 않을 보호 파일 여부 반환 (AI_RULES.md, *.command, code_*.txt)"""
    fn = str(filename or "").strip()
    if not fn:
        return False
    low = fn.lower()
    if fn in BLACKBOX_PROTECTED_FILES or low.endswith(".command"):
        return True
    if (low.startswith("code_") or low.startswith("total_code")) and low.endswith(".txt"):
        return True
    return False


def prune_blackbox_dir(max_keep=3):
    """통합 blackbox/ 폴더 정리:
    1) 보호 파일(AI_RULES.md 및 실행 도구 .command 파일)은 절대 삭제하지 않음
    2) 구버전 일시 포함 파일(*(HHMM-MMDD).*)을 자동 정리
    3) 고정 파일(report_test.md, report_upload.md, report_login.md, test.mp4, upload.mp4) 외 잔여 파일을 유형별 최신 max_keep개만 유지"""
    bb_dir = get_blackbox_dir()
    if not os.path.isdir(bb_dir):
        return []
    legacy_ts_re = re.compile(r"^(?:report_)?(?:login|upload|test)_\(\d{4}-\d{4}\)\.[A-Za-z0-9]+$", re.IGNORECASE)
    category_exts = {
        "video": (".mp4", ".webm", ".mov"),
        "report": (".md",),
        "image": (".png", ".jpg", ".jpeg"),
        "log": (".log", ".txt"),
    }
    removed = []
    buckets = {k: [] for k in category_exts}
    for fn in os.listdir(bb_dir):
        if is_blackbox_protected_file(fn):
            continue
        fp = os.path.join(bb_dir, fn)
        if not os.path.isfile(fp):
            continue
        if legacy_ts_re.match(fn):
            try:
                os.remove(fp)
                removed.append(fn)
            except Exception:
                pass
            continue
        low = fn.lower()
        for cat, exts in category_exts.items():
            if low.endswith(exts):
                try:
                    buckets[cat].append((os.path.getmtime(fp), fn, fp))
                except Exception:
                    pass
                break
    for _, items in buckets.items():
        items.sort(key=lambda x: (x[0], x[1]), reverse=True)
        for _, _, old_fp in items[max_keep:]:
            try:
                os.remove(old_fp)
                removed.append(os.path.basename(old_fp))
            except Exception:
                pass
    return removed


def prune_blackbox_upload_dir(max_keep=3):
    """기존 호환 래퍼: 통합 blackbox/ 폴더 유형별 최신 max_keep개 자동 유지"""
    return prune_blackbox_dir(max_keep=max_keep)


import threading as _pw_threading

_FORCE_STOP_KEEP_LOCK = _pw_threading.Lock()
_FORCE_STOP_KEEP_BROWSER = False
_HELD_PLAYWRIGHT_SESSIONS = []
_HELD_PLAYWRIGHT_REFS = []


def set_force_stop_keep_browser(enabled):
    """강제 중지 시 자동화 브라우저 창을 닫지 않고 유지할지 여부를 설정."""
    global _FORCE_STOP_KEEP_BROWSER
    with _FORCE_STOP_KEEP_LOCK:
        _FORCE_STOP_KEEP_BROWSER = bool(enabled)


def is_force_stop_keep_browser():
    """현재 강제 중지로 브라우저 창 유지 상태인지 반환."""
    with _FORCE_STOP_KEEP_LOCK:
        return bool(_FORCE_STOP_KEEP_BROWSER)


def has_held_playwright_sessions():
    """강제 중지로 열어둔 채 유지 중인 Playwright 세션/브라우저 참조 존재 여부."""
    with _FORCE_STOP_KEEP_LOCK:
        return bool(_HELD_PLAYWRIGHT_SESSIONS or _HELD_PLAYWRIGHT_REFS)


class ManagedPlaywrightSession:
    """sync_playwright() 래퍼:
    - 일반 종료/오류/단일 플랫폼 건너뛰기 시 Playwright와 브라우저를 정상 종료
    - 강제 중지(is_force_stop_keep_browser() == True) 시 Playwright 드라이버를 종료하지 않고
      참조를 보존해 원장님이 멈춘 지점의 브라우저 화면을 그대로 눈으로 확인할 수 있도록 유지"""

    def __init__(self):
        self._cm = None
        self.p = None

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self._cm = sync_playwright()
        self.p = self._cm.__enter__()
        return self.p

    def __exit__(self, exc_type, exc_val, exc_tb):
        if is_force_stop_keep_browser():
            with _FORCE_STOP_KEEP_LOCK:
                if self._cm is not None:
                    _HELD_PLAYWRIGHT_SESSIONS.append(self._cm)
            return False
        try:
            if self._cm is not None:
                return self._cm.__exit__(exc_type, exc_val, exc_tb)
        except Exception:
            pass
        return False


def open_playwright_session():
    """모든 업로더 공용 Playwright 컨텍스트 매니저 (강제 중지 시 창 유지 지원)."""
    return ManagedPlaywrightSession()


def release_held_playwright_sessions(kill_chrome_fn=None):
    """다음 업로드/로그인 시작 시 직전 강제 중지로 열어둔 브라우저·Playwright 드라이버를 충돌 없이 안전 정리."""
    with _FORCE_STOP_KEEP_LOCK:
        global _FORCE_STOP_KEEP_BROWSER
        _FORCE_STOP_KEEP_BROWSER = False
        held_cms = list(_HELD_PLAYWRIGHT_SESSIONS)
        _HELD_PLAYWRIGHT_SESSIONS.clear()
        _HELD_PLAYWRIGHT_REFS.clear()

    had_held = bool(held_cms)

    # 1) 강제 중지 시 열어둔 자동화 크롬 프로세스를 먼저 안전 종료(SIGTERM -> SIGKILL / Stop-Process)
    if callable(kill_chrome_fn):
        try:
            kill_chrome_fn()
        except Exception:
            pass

    # 2) 유지해 두었던 Playwright Node 드라이버 서브프로세스만 스레드 안전하게 정리
    for cm in held_cms:
        try:
            pw_obj = getattr(cm, "_playwright", None)
            impl = getattr(pw_obj, "_impl_obj", None) if pw_obj is not None else None
            conn = getattr(impl, "_connection", None) if impl is not None else None
            transport = getattr(conn, "_transport", None) if conn is not None else None
            proc = getattr(transport, "_proc", None) if transport is not None else None
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        except Exception:
            pass

    # 3) Windows 환경에서는 직전 크롬 종료 후 영구 프로필 파일 잠금 해제가 지연될 수 있어 안전 대기 후 잠금 정리
    if sys.platform == "win32" and (had_held or callable(kill_chrome_fn)):
        time.sleep(1.5)
        wait_chrome_profile_unlock(timeout_sec=3.0)
    else:
        cleanup_chrome_profile_locks()
    return had_held


def finalize_playwright_session(
    platform_name,
    mode=None,
    login_only=False,
    page=None,
    context=None,
    browser=None,
    video_obj=None,
    record_dir=None,
    platform_label=None,
    keep_browser_open=None,
):
    """finally 블록 공용 정리기:
    1) 종료 직전 진단 스냅샷(URL/버튼) 확보 및 최신 영구 프로필 쿠키를 auth_data/로 동기화
    2) 강제 중지(keep_browser_open / is_force_stop_keep_browser) 시 브라우저 창을 닫지 않고 현재 화면 유지 + 녹화본 안전 복사
    3) 일반 종료 시 page -> context -> browser 안전 종료 및 녹화 클립을 blackbox/로 안전 이동"""
    label = platform_label or platform_name
    resolved_mode = _resolve_blackbox_mode(mode=mode, login_only=login_only)
    is_login_mode = resolved_mode == "login"
    should_keep_open = is_force_stop_keep_browser() if keep_browser_open is None else bool(keep_browser_open)
    test_target = _next_test_blackbox_path(platform_name) if (not is_login_mode and get_test_blackbox_dir()) else ""
    target_path = "" if is_login_mode else (test_target or get_blackbox_path(platform_name, mode=resolved_mode))
    rel_target = os.path.relpath(target_path, get_base_dir()).replace("\\", "/") if target_path else ""

    # 페이지가 아직 열려 있다면 닫기/정지 직전 URL·버튼 진단 스냅샷 최신화
    try:
        if page is not None and not _is_page_closed_safely(page):
            record_platform_diagnostics(platform_name, page=page)
    except Exception:
        pass

    # persistent context 정리 직전에 최신 쿠키를 auth_data/에 반영해 대시보드 신호등 자동 갱신
    try:
        if context is not None:
            sync_cookies_from_persistent_context(context)
    except Exception:
        pass

    vp = None
    if not is_login_mode:
        try:
            v_ref = video_obj
            if v_ref is None and page is not None:
                v_ref = page.video
            if v_ref is not None:
                vp = v_ref.path()
        except Exception:
            vp = None

    # 강제 중지 시: 브라우저 창을 닫지 않고 그대로 유지하며 녹화본은 안전 복사만 시도
    if should_keep_open:
        with _FORCE_STOP_KEEP_LOCK:
            _HELD_PLAYWRIGHT_REFS.append((page, context, browser))
        saved_path = None
        if not is_login_mode and target_path:
            cand = None
            if vp and os.path.isfile(vp) and os.path.getsize(vp) > 0:
                cand = vp
            elif record_dir and os.path.isdir(record_dir):
                webms = [
                    os.path.join(record_dir, f)
                    for f in os.listdir(record_dir)
                    if f.lower().endswith(".webm") and os.path.isfile(os.path.join(record_dir, f))
                ]
                non_empty = [w for w in webms if os.path.getsize(w) > 0]
                if non_empty:
                    cand = max(non_empty, key=lambda x: os.path.getmtime(x))
            if cand:
                try:
                    os.makedirs(os.path.dirname(target_path), exist_ok=True)
                    shutil.copy2(cand, target_path)
                    saved_path = target_path
                except Exception:
                    pass
        print(f"🛑 [{label}] 강제 중지 — 브라우저 창을 닫지 않고 현재 화면에서 정지했습니다.", flush=True)
        return saved_path

    # page -> context 순서로 닫아야 Playwright가 .webm 트레일러를 정상 기록하고 파일을 닫음
    try:
        if page is not None and not page.is_closed():
            page.close()
    except Exception:
        pass
    try:
        if context is not None:
            context.close()
    except Exception:
        pass
    try:
        if browser is not None:
            browser.close()
    except Exception:
        pass
    # Windows 환경에서는 브라우저 종료 직후 크롬 프로필 파일 핸들 해제에 수백 ms~1초가 걸릴 수 있어 충돌 방지 대기
    if sys.platform == "win32" and (context is not None or browser is not None):
        time.sleep(0.8)
        wait_chrome_profile_unlock(timeout_sec=2.5)

    if is_login_mode:
        if record_dir and os.path.isdir(record_dir):
            try:
                shutil.rmtree(record_dir, ignore_errors=True)
            except Exception:
                pass
        return None

    # 녹화 파일 flush 및 OS 파일 잠금 해제 대기 (최대 약 1.8초)
    src_video = None
    last_size = -1
    for _ in range(12):
        cand = None
        if vp and os.path.isfile(vp):
            cand = vp
        elif record_dir and os.path.isdir(record_dir):
            webms = [
                os.path.join(record_dir, f)
                for f in os.listdir(record_dir)
                if f.lower().endswith(".webm") and os.path.isfile(os.path.join(record_dir, f))
            ]
            if webms:
                cand = max(webms, key=lambda x: os.path.getmtime(x))
        if cand and os.path.isfile(cand):
            try:
                sz = os.path.getsize(cand)
            except Exception:
                sz = 0
            if sz > 0 and sz == last_size:
                src_video = cand
                break
            last_size = sz
            src_video = cand
        time.sleep(0.15)

    saved_path = None
    # 공유 세션(예: 네이버 블로그→클립 2개 탭)으로 record_dir에 여러 .webm 클립이 있는 경우 모두 순서대로 보존
    if test_target and record_dir and os.path.isdir(record_dir):
        extra_webms = sorted(
            [
                os.path.join(record_dir, f)
                for f in os.listdir(record_dir)
                if f.lower().endswith(".webm") and os.path.isfile(os.path.join(record_dir, f)) and os.path.getsize(os.path.join(record_dir, f)) > 0
            ],
            key=lambda x: os.path.getmtime(x),
        )
        if len(extra_webms) >= 2:
            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            for idx_w, wpath in enumerate(extra_webms):
                dst_w = target_path if idx_w == 0 else _next_test_blackbox_path(f"{platform_name}_{idx_w + 1}")
                if not dst_w:
                    continue
                try:
                    shutil.move(wpath, dst_w)
                    saved_path = saved_path or dst_w
                except Exception:
                    try:
                        shutil.copy2(wpath, dst_w)
                        saved_path = saved_path or dst_w
                    except Exception:
                        pass
            src_video = None

    if target_path and src_video and os.path.isfile(src_video) and os.path.getsize(src_video) > 0:
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        for _ in range(4):
            try:
                shutil.move(src_video, target_path)
                saved_path = target_path
                break
            except Exception:
                try:
                    shutil.copy2(src_video, target_path)
                    saved_path = target_path
                    try:
                        os.remove(src_video)
                    except Exception:
                        pass
                    break
                except Exception:
                    time.sleep(0.25)

    if record_dir and os.path.isdir(record_dir):
        try:
            shutil.rmtree(record_dir, ignore_errors=True)
        except Exception:
            pass

    if saved_path and os.path.isfile(saved_path):
        if test_target:
            kind_label = "테스트 모드" if get_blackbox_session_kind() == "test" else "업로드 세션"
            print(f"🎥 [{label}] {kind_label} 녹화 클립 확보 완료", flush=True)
        else:
            prune_blackbox_dir(max_keep=3)
            print(f"🎥 [{label}] 블랙박스 녹화 저장 완료: {rel_target}", flush=True)
    else:
        print(f"ℹ️ [{label}] 블랙박스 녹화 파일 미생성 (예정 경로: {rel_target})", flush=True)
    return saved_path


def get_profile_path():
    return get_auth_file("user_profile.json")


def is_valid_cookie_file(path, auto_clean=True):
    """쿠키 파일 존재·크기(>10B)·유효 JSON dict·비어있지 않은 cookies(또는 origins) 보유 여부를 검사.
    0바이트이거나 깨진 JSON인 경우 auto_clean=True이면 손상 파일을 안전하게 자동 삭제."""
    if not path or not os.path.exists(path):
        return False
    try:
        if os.path.getsize(path) <= 10:
            raise ValueError("cookie file is empty or too small")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("cookie file root is not dict")
        cookies = data.get("cookies")
        origins = data.get("origins")
        has_cookies = isinstance(cookies, list) and len(cookies) > 0
        has_origins = isinstance(origins, list) and len(origins) > 0
        return has_cookies or has_origins
    except Exception:
        if auto_clean:
            try:
                os.remove(path)
            except Exception:
                pass
        return False


def parse_region_tags(raw, max_count=3):
    """지역 기반 해시태그 입력값(예: '마곡나루/마곡/발산역' 또는 구버전 '마곡나루미용실, 마곡미용실, 발산역미용실')을
    최대 max_count(기본 3)개의 '#' 없는 순수 지역 해시태그 리스트(['마곡나루미용실', ...])로 파싱."""
    s = str(raw or "").strip()
    if not s:
        return []
    if "/" in s or "," in s or "\n" in s:
        raw_parts = re.split(r"[/,\n]+", s)
    elif s.count("#") >= 2:
        raw_parts = re.findall(r"#([^\s#,/]+)", s)
    else:
        raw_parts = [s]

    tags = []
    seen = set()
    for part in raw_parts:
        tok = re.sub(r"[\s#,·•/]+", "", str(part or "")).strip()
        if not tok:
            continue
        has_suffix = bool(re.search(r"(?:미용실|헤어샵|헤어살롱|헤어)$", tok))
        if has_suffix:
            cand = tok
            if cand.lower() not in seen:
                seen.add(cand.lower())
                tags.append(cand)
        else:
            # 구버전 단일 지역명(예: '강남역' -> 강남역미용실, 강남미용실 / '강남' -> 강남미용실) 호환
            if len(raw_parts) == 1 and tok.endswith("역") and len(tok) >= 3:
                for cand in (f"{tok}미용실", f"{tok[:-1]}미용실"):
                    if cand.lower() not in seen:
                        seen.add(cand.lower())
                        tags.append(cand)
            else:
                cand = f"{tok}미용실"
                if cand.lower() not in seen:
                    seen.add(cand.lower())
                    tags.append(cand)
        if len(tags) >= max_count:
            break
    return tags[:max_count]


def normalize_region_keyword(raw):
    """지역 기반 해시태그 입력칸 정규화: '/' 구분자(기존 ',' 하위 호환)로 분리하고
    공백·'#'·'미용실' 접미사를 제거해 '마곡나루/마곡/발산역' 형태로 깔끔하게 정리."""
    s = str(raw or "").strip()
    if not s:
        return ""
    if "/" in s or "," in s or "\n" in s:
        raw_parts = re.split(r"[/,\n]+", s)
    elif s.count("#") >= 2:
        raw_parts = re.findall(r"#([^\s#,/]+)", s)
    else:
        raw_parts = [s]

    cleaned_parts = []
    seen = set()
    for part in raw_parts:
        tok = re.sub(r"[\s#,·•/]+", "", str(part or "")).strip()
        tok = re.sub(r"미용실$", "", tok).strip()
        if not tok:
            continue
        tl = tok.lower()
        if tl not in seen:
            seen.add(tl)
            cleaned_parts.append(tok)
        if len(cleaned_parts) >= 3:
            break
    return "/".join(cleaned_parts)


INPOCK_URL_PREFIX = "https://link.inpock.co.kr/"


def normalize_booking_url(raw):
    """대표 통합 링크(인포크링크) 정규화:
    - 핸들(예: 'myid')만 입력되면 'https://link.inpock.co.kr/myid'로 결합
    - 전체 인포크링크 주소(https://link.inpock.co.kr/myid 등)는 깔끔하게 정규화
    - https:// 또는 http://로 시작하는 타사 예약 링크는 원문 그대로 보존"""
    s = str(raw or "").strip()
    if not s:
        return ""
    low = s.lower()
    if low.startswith("http://") or low.startswith("https://"):
        m = re.match(r"^https?://(?:www\.)?link\.inpock\.co\.kr/(.+)$", s, re.IGNORECASE)
        if m:
            handle = m.group(1).strip().lstrip("/").lstrip("@")
            return f"{INPOCK_URL_PREFIX}{handle}" if handle else ""
        return s
    m_bare = re.match(r"^(?:www\.)?link\.inpock\.co\.kr/(.+)$", s, re.IGNORECASE)
    if m_bare:
        handle = m_bare.group(1).strip().lstrip("/").lstrip("@")
        return f"{INPOCK_URL_PREFIX}{handle}" if handle else ""
    handle = s.lstrip("/").lstrip("@").strip()
    return f"{INPOCK_URL_PREFIX}{handle}" if handle else ""


def extract_naver_blog_id(raw):
    """네이버 블로그 전체 URL, 이메일(id@naver.com) 또는 아이디에서 순수 블로그 ID만 자동 추출"""
    s = str(raw or "").strip()
    if not s:
        return ""
    m_q = re.search(r"[?&]blogId=([A-Za-z0-9._-]+)", s, re.IGNORECASE)
    if m_q:
        return m_q.group(1).strip()
    m_u = re.search(r"(?:m\.)?blog\.naver\.com/([A-Za-z0-9._-]+)", s, re.IGNORECASE)
    if m_u:
        cand = m_u.group(1).strip()
        if cand.lower() not in ("postlist.naver", "postview.naver", "goblogwrite.naver", "myblog.naver"):
            return cand
    s = re.sub(r"^https?://", "", s, flags=re.IGNORECASE).strip("/")
    s = s.split("/")[0].split("?")[0].strip().lstrip("@")
    if "@" in s:
        s = s.split("@", 1)[0].strip()
    return s


def extract_pinterest_id(raw):
    """핀터레스트 전체 URL, 이메일 또는 아이디에서 순수 프로필 ID만 자동 추출"""
    s = str(raw or "").strip()
    if not s:
        return ""
    m_u = re.search(r"pinterest\.[a-z.]+/([A-Za-z0-9._-]+)", s, re.IGNORECASE)
    if m_u:
        cand = m_u.group(1).strip()
        if cand.lower() not in ("pin", "pin-creation-tool", "pin-builder", "ideas", "search", "settings", "login"):
            return cand
    s = re.sub(r"^https?://", "", s, flags=re.IGNORECASE).strip("/")
    s = s.split("/")[0].split("?")[0].strip().lstrip("@")
    if "@" in s:
        s = s.split("@", 1)[0].strip()
    return s


def extract_instagram_id(raw):
    """인스타그램 전체 URL 또는 @아이디에서 순수 인스타그램 아이디만 자동 추출"""
    s = str(raw or "").strip()
    if not s:
        return ""
    m_u = re.search(r"instagram\.com/@?([A-Za-z0-9._]+)", s, re.IGNORECASE)
    if m_u:
        cand = m_u.group(1).strip().lstrip("@")
        if cand.lower() in ("accounts", "explore", "direct", "reels", "reel", "p", "stories", "tv", "login"):
            return ""
        return cand
    if re.search(r"instagram\.com", s, re.IGNORECASE):
        return ""
    s = re.sub(r"^https?://", "", s, flags=re.IGNORECASE).strip("/")
    s = s.split("/")[0].split("?")[0].strip().lstrip("@")
    if "@" in s:
        s = s.split("@", 1)[0].strip()
    return s


_IG_RESERVED_PATHS = {
    "accounts", "explore", "direct", "reels", "reel", "p", "stories", "tv",
    "login", "logout", "signup", "about", "legal", "developer", "developers",
    "emails", "challenge", "session", "api", "create", "notifications",
    "search", "messages", "home", "web", "lite", "meta", "nametag",
}


def extract_instagram_username_from_page(page):
    """로그인된 인스타그램 화면의 좌측 [프로필] 링크(href)에서 username 자동 추출"""
    if page is None:
        return ""
    try:
        if page.is_closed():
            return ""
        cur_u = (page.url or "").lower()
    except Exception:
        return ""
    if "instagram.com" not in cur_u or any(k in cur_u for k in ("/accounts/login", "two_factor", "/challenge/")):
        return ""
    try:
        if is_any_locator_visible(page, 'input[name="username"], input[name="password"]'):
            return ""
    except Exception:
        pass

    try:
        hrefs = page.evaluate(
            """() => {
                const out = [];
                const pushHref = (a) => {
                    if (!a) return;
                    const h = (a.getAttribute('href') || '').trim();
                    if (h && h.startsWith('/')) out.push(h);
                };
                // 1순위: 좌측/상단 네비게이션 영역 내부의 [프로필] 텍스트 또는 프로필 사진 링크
                const navLinks = Array.from(document.querySelectorAll('nav a[href], div[role="navigation"] a[href], aside a[href]'));
                const seen = new Set();
                for (const a of navLinks) {
                    if (seen.has(a)) continue;
                    seen.add(a);
                    const txt = (a.innerText || a.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                    const aria = (a.getAttribute('aria-label') || '').trim().toLowerCase();
                    const hasProfileText = (txt === '프로필' || txt === 'profile' || aria === '프로필' || aria === 'profile');
                    const img = a.querySelector('img[alt]');
                    const imgAlt = img ? (img.getAttribute('alt') || '').toLowerCase() : '';
                    const hasProfileImg = imgAlt.includes('프로필 사진') || imgAlt.includes('profile picture');
                    if (hasProfileText || hasProfileImg) {
                        pushHref(a);
                    }
                }
                // 2순위: 네비게이션 태그가 생략된 레이아웃에서는 정확히 '프로필'/'Profile' 라벨을 가진 링크만 허용
                // (피드·스토리의 타인 프로필 사진 오추출 원천 차단)
                for (const a of document.querySelectorAll('a[href]')) {
                    if (seen.has(a)) continue;
                    seen.add(a);
                    const txt = (a.innerText || a.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                    const aria = (a.getAttribute('aria-label') || '').trim().toLowerCase();
                    const svg = a.querySelector('svg[aria-label]');
                    const svgAria = svg ? (svg.getAttribute('aria-label') || '').trim().toLowerCase() : '';
                    if (txt === '프로필' || txt === 'profile' || aria === '프로필' || aria === 'profile' || svgAria === '프로필' || svgAria === 'profile') {
                        pushHref(a);
                    }
                }
                return out;
            }"""
        )
    except Exception:
        hrefs = []

    for h in (hrefs or []):
        m = re.match(r"^/([A-Za-z0-9._]{1,30})/?(?:[?#].*)?$", str(h or "").strip())
        if not m:
            continue
        cand = m.group(1).strip()
        if cand.lower() in _IG_RESERVED_PATHS:
            continue
        cleaned = extract_instagram_id(cand)
        if cleaned and cleaned.lower() not in _IG_RESERVED_PATHS:
            return cleaned
    return ""


def auto_extract_and_save_profile_id(page, platform):
    """로그인된 인스타그램 페이지에서 좌측 [프로필] 링크 username을 추출해 user_profile.json에 자동 저장.
    새로 저장(또는 갱신)된 경우 추출된 username 문자열 반환, 변동 없으면 '' 반환."""
    plat = str(platform or "").strip().lower()
    if plat in ("ig", "instagram"):
        username = extract_instagram_username_from_page(page)
        field_key = "instagram_id"
    else:
        return ""
    if not username:
        return ""
    try:
        prof = load_profile()
        if str(prof.get(field_key) or "").strip() == username:
            return ""
        save_profile({field_key: username}, is_draft=True)
        return username
    except Exception:
        return ""


def _clean_blog_categories(raw_cats):
    """블로그 게시판 목록 정제 ('오시는 길' 고정글용 제외, 중복 제거)"""
    if isinstance(raw_cats, str):
        items = re.split(r"[,\n]+", raw_cats)
    elif isinstance(raw_cats, list):
        items = raw_cats
    else:
        items = []
    out = []
    seen = set()
    for item in items:
        c = str(item or "").strip()
        if not c:
            continue
        if c.replace(" ", "") in ("오시는길", "오시는길안내"):
            continue
        low = c.lower()
        if low not in seen:
            seen.add(low)
            out.append(c)
    return out


def _clean_enabled_platforms(raw_plats):
    if not isinstance(raw_plats, list):
        return list(ALL_PLATFORM_KEYS)
    cleaned = [p for p in raw_plats if p in ALL_PLATFORM_KEYS]
    return list(dict.fromkeys(cleaned))


def load_profile():
    """auth_data/user_profile.json 로드. 구버전 Men/Women 2칸 설정도 blog_categories로 자동 호환."""
    path = get_profile_path()
    prof = dict(EMPTY_PROFILE_TEMPLATE)
    prof["enabled_platforms"] = list(ALL_PLATFORM_KEYS)
    prof["blog_categories"] = []

    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k in EMPTY_PROFILE_TEMPLATE:
                    if k in data:
                        prof[k] = data[k]
                prof["enabled_platforms"] = _clean_enabled_platforms(data.get("enabled_platforms"))
                cats = _clean_blog_categories(data.get("blog_categories"))
                if not cats:
                    legacy_cats = []
                    for lk in ("naver_blog_cat_men", "naver_blog_cat_women"):
                        lv = str(data.get(lk) or "").strip()
                        if lv:
                            legacy_cats.append(lv)
                    cats = _clean_blog_categories(legacy_cats)
                prof["blog_categories"] = cats
                prof["region_keyword"] = normalize_region_keyword(prof.get("region_keyword", ""))
                prof["naver_blog_id"] = extract_naver_blog_id(prof.get("naver_blog_id", ""))
                prof["pinterest_id"] = extract_pinterest_id(prof.get("pinterest_id", ""))
                prof["instagram_id"] = extract_instagram_id(prof.get("instagram_id", ""))
                pm = str(prof.get("prompt_mode") or "standard").strip().lower()
                prof["prompt_mode"] = "custom" if pm == "custom" else "standard"
                prof["custom_style_guide"] = str(prof.get("custom_style_guide") or "").strip()
                raw_checks = data.get("onboarding_checks")
                prof["onboarding_checks"] = {str(k): bool(v) for k, v in raw_checks.items()} if isinstance(raw_checks, dict) else {}
                prof["prompt_copied"] = bool(data.get("prompt_copied", False))
                try:
                    prof["onboarding_step"] = max(0, min(2, int(prof.get("onboarding_step") or 0)))
                except Exception:
                    prof["onboarding_step"] = 0
                prof["onboarding_completed"] = bool(data.get("onboarding_completed", False))
                prof["is_configured"] = bool(data.get("is_configured", False)) and bool((prof.get("salon_name") or "").strip())
        except Exception:
            pass
    return prof


def save_profile(data, is_draft=False):
    """개인화·매장 설정을 auth_data/user_profile.json에 저장 (임시 저장 및 완료 저장 모두 지원)."""
    prof = load_profile()
    str_fields = [
        "salon_name",
        "region_keyword",
        "designer_name",
        "specialty",
        "booking_url",
        "naver_booking_url",
        "naver_blog_cat_men",
        "naver_blog_cat_women",
        "pinterest_board",
        "naver_blog_id",
        "pinterest_id",
        "instagram_id",
        "place_search_keyword",
        "personal_banned_tags",
        "salon_address",
        "location_guide",
        "parking_guide",
        "business_hours",
        "custom_style_guide",
    ]
    for k in str_fields:
        if k in data:
            val = data.get(k)
            cleaned = "" if val is None else str(val).strip()
            if k == "region_keyword":
                cleaned = normalize_region_keyword(cleaned)
            elif k == "booking_url":
                cleaned = normalize_booking_url(cleaned)
            elif k == "naver_blog_id":
                cleaned = extract_naver_blog_id(cleaned)
            elif k == "pinterest_id":
                cleaned = extract_pinterest_id(cleaned)
            elif k == "instagram_id":
                cleaned = extract_instagram_id(cleaned)
            prof[k] = cleaned

    if "prompt_mode" in data:
        pm = str(data.get("prompt_mode") or "standard").strip().lower()
        prof["prompt_mode"] = "custom" if pm == "custom" else "standard"

    if "onboarding_checks" in data and isinstance(data.get("onboarding_checks"), dict):
        prof["onboarding_checks"] = {str(k): bool(v) for k, v in data.get("onboarding_checks").items()}

    if "prompt_copied" in data:
        prof["prompt_copied"] = bool(data.get("prompt_copied"))

    if "salon_name" in data and not (data.get("place_search_keyword") or "").strip():
        prof["place_search_keyword"] = prof.get("salon_name", "")

    if "blog_categories" in data:
        prof["blog_categories"] = _clean_blog_categories(data.get("blog_categories"))
    elif "naver_blog_cat_men" in data or "naver_blog_cat_women" in data:
        prof["blog_categories"] = _clean_blog_categories(
            [prof.get("naver_blog_cat_men", ""), prof.get("naver_blog_cat_women", "")]
        )

    if "enabled_platforms" in data:
        prof["enabled_platforms"] = _clean_enabled_platforms(data.get("enabled_platforms"))

    if "onboarding_step" in data:
        try:
            prof["onboarding_step"] = max(0, min(2, int(data.get("onboarding_step") or 0)))
        except Exception:
            pass

    if "onboarding_completed" in data:
        prof["onboarding_completed"] = bool(data.get("onboarding_completed"))

    if not is_draft:
        prof["is_configured"] = bool((prof.get("salon_name") or "").strip())
        if prof["is_configured"] and prof.get("onboarding_step", 0) >= 2:
            prof["onboarding_completed"] = True
    else:
        if (prof.get("salon_name") or "").strip() and prof.get("onboarding_completed"):
            prof["is_configured"] = True

    path = get_profile_path()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(prof, f, ensure_ascii=False, indent=2)
    return prof


def get_salon_name(profile=None, fallback=""):
    prof = profile if isinstance(profile, dict) else load_profile()
    return (prof.get("salon_name") or "").strip() or fallback


def get_salon_address(profile=None):
    prof = profile if isinstance(profile, dict) else load_profile()
    return (prof.get("salon_address") or "").strip()


def get_place_search_keyword(profile=None):
    """스마트플레이스 지도 검색어는 매장명과 통합하여 매장명을 최우선으로 사용"""
    prof = profile if isinstance(profile, dict) else load_profile()
    return (prof.get("salon_name") or prof.get("place_search_keyword") or "").strip()


def get_region_keyword(profile=None):
    """첫 번째 대표 지역명 반환 ('미용실' 접미사 제외 — 블로그 제목·인사말 용도)"""
    prof = profile if isinstance(profile, dict) else load_profile()
    tags = parse_region_tags(prof.get("region_keyword") or "", max_count=3)
    if not tags:
        return ""
    first = re.sub(r"(?:미용실|헤어샵|헤어살롱|헤어)$", "", tags[0]).strip()
    return first or tags[0]


def get_region_tags(profile=None, max_count=2):
    """사용자의 지역 기반 해시태그 입력값에서 자연 검색용 지역 해시태그(기본 핵심 2개, 최대 3개) 동적 반환"""
    prof = profile if isinstance(profile, dict) else load_profile()
    return parse_region_tags(prof.get("region_keyword") or "", max_count=max_count)


def get_blog_categories(profile=None):
    prof = profile if isinstance(profile, dict) else load_profile()
    return _clean_blog_categories(prof.get("blog_categories"))


def is_profile_ready(profile=None):
    """업로드 진행에 필요한 최소 기본 정보(매장명)가 설정되어 있는지 확인"""
    prof = profile if isinstance(profile, dict) else load_profile()
    return bool((prof.get("salon_name") or "").strip())


def recommend_blog_category(text, categories, men_keywords=None):
    """사용자 등록 블로그 게시판 목록에서 본문 내용에 가장 잘 맞는 게시판 이름을 자동 추천"""
    cats = _clean_blog_categories(categories)
    if not cats:
        return ""
    t_low = (text or "").lower()

    # 1) 게시판 이름 자체가 본문에 직접 등장하면 우선 매칭 (Men/Women 외 커스텀 게시판 지원)
    for c in cats:
        c_low = c.lower().strip()
        if len(c_low) >= 2 and c_low not in ("men", "women", "남자", "여자") and c_low in t_low:
            return c
        # 슬래시/중점 구분 토큰 매칭 (예: '복구·클리닉' -> '복구', '클리닉')
        for part in re.split(r"[\s·•/,&+\-]+", c_low):
            if len(part) >= 2 and part not in ("men", "women", "남자", "여자", "스타일", "헤어") and part in t_low:
                return c

    # 2) 남성/여성 시술 키워드 판별 후 남/Men 또는 여/Women 게시판 자동 매칭
    m_kws = men_keywords or (
        "남자", "남성", "맨즈", "멘즈", "다운펌", "가르마", "애즈펌", "시스루댄디",
        "아이비리그", "리젠트", "가일", "포마드", "크롭", "쉐도우", "스핀스왈로",
        "페이드", "바버", "투블럭", "상고", "슬릭백", "드롭컷", "파일럿컷",
        "men", "mens", "male", "barber", "crop", "fade",
    )
    is_men = any(kw in t_low for kw in m_kws)
    if is_men:
        for c in cats:
            cl = c.lower()
            if any(k in cl for k in ("남", "men", "man", "맨즈", "멘즈", "바버")):
                return c
    else:
        for c in cats:
            cl = c.lower()
            if any(k in cl for k in ("여", "women", "woman", "레이디", "우먼")):
                return c

    return cats[0]


DESIGNER_TITLE_SUFFIXES = (
    "대표원장",
    "수석디자이너",
    "수석실장",
    "부원장",
    "디자이너",
    "선생님",
    "원장",
    "실장",
    "팀장",
    "점장",
    "매니저",
    "쌤",
)


def _extract_designer_banned_variants(designer_name):
    """디자이너 이름·직책에서 (1) 공백 제거 전체 형태(예: '카일원장')와
    (2) 직책을 떼어낸 순수 이름 형태(예: '카일')를 소문자 set으로 추출."""
    raw = str(designer_name or "").strip()
    if not raw:
        return set()
    variants = set()
    compact = re.sub(r"\s+", "", raw).lower()
    if compact:
        variants.add(compact)

    # 1) 공백 분리 토큰에서 직책 토큰 제거
    title_set = {t.lower() for t in DESIGNER_TITLE_SUFFIXES}
    tokens = [tok.strip() for tok in re.split(r"\s+", raw) if tok.strip()]
    non_title_tokens = [tok for tok in tokens if tok.lower() not in title_set]
    base_cand = re.sub(r"\s+", "", "".join(non_title_tokens)).lower() if non_title_tokens else compact

    # 2) 붙여 쓴 직책 접미사/접두사 제거 (예: '카일원장' -> '카일', '지민쌤' -> '지민')
    stripped = base_cand
    for title in DESIGNER_TITLE_SUFFIXES:
        t_low = title.lower()
        if stripped.endswith(t_low) and len(stripped) > len(t_low):
            stripped = stripped[: -len(t_low)]
            break
    for title in DESIGNER_TITLE_SUFFIXES:
        t_low = title.lower()
        if stripped.startswith(t_low) and len(stripped) > len(t_low):
            stripped = stripped[len(t_low):]
            break

    if stripped:
        variants.add(stripped)
    return variants


def get_effective_banned_tags(profile=None):
    """매장 공통 금지태그 + 개인 제외 태그(하위 호환) + 디자이너명(전체·직책 제거 순수 이름)을 소문자 set으로 병합 반환."""
    prof = profile if isinstance(profile, dict) else load_profile()
    banned = {t.strip().lower() for t in COMMON_BANNED_TAGS if t and t.strip()}

    raw_personal = prof.get("personal_banned_tags", "") or ""
    items = raw_personal if isinstance(raw_personal, list) else str(raw_personal).split(",")
    for item in items:
        cleaned = str(item).replace("#", "").strip().lower()
        if cleaned:
            banned.add(cleaned)

    d_name = (prof.get("designer_name") or "").strip()
    if d_name:
        banned.update(_extract_designer_banned_variants(d_name))

    return banned


def launch_chromium(playwright_obj, headless=False, args=None):
    """Chrome 채널 실행을 우선 시도하고, 크롬 미설치 PC에서는 기본 번들 Chromium으로 자동 폴백.
    --no-sandbox 경고 배너 제거를 위해 chromium_sandbox=True 및 ignore_default_args 적용."""
    launch_args = _sanitize_chromium_args(args)
    launch_kwargs = {
        "headless": headless,
        "args": launch_args,
        "chromium_sandbox": True,
        "ignore_default_args": list(CHROME_DISALLOWED_SANDBOX_FLAGS) + ["--enable-automation"],
    }
    try:
        return playwright_obj.chromium.launch(channel="chrome", **launch_kwargs)
    except Exception as e:
        print(f"ℹ️ [브라우저] Chrome 채널 실행 불가({e}) → 기본 Chromium으로 자동 전환합니다.", flush=True)
        return playwright_obj.chromium.launch(**launch_kwargs)


def copy_to_clipboard(text):
    """macOS(pbcopy)와 Windows(pyperclip / PowerShell UTF-8 Set-Clipboard) 모두에서 한글 깨짐 없이 클립보드 복사"""
    content = text or ""
    if sys.platform == "darwin":
        try:
            subprocess.run(["pbcopy"], input=content.encode("utf-8"), check=True, timeout=2)
            return True
        except Exception:
            return False

    if sys.platform == "win32":
        try:
            import pyperclip
            pyperclip.copy(content)
            return True
        except Exception:
            pass
        try:
            ps_cmd = (
                "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
                "Set-Clipboard -Value ([Console]::In.ReadToEnd())"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                input=content.encode("utf-8"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=4,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return True
        except Exception:
            return False

    try:
        import pyperclip
        pyperclip.copy(content)
        return True
    except Exception:
        return False


def wait_for_test_mode_close(context, label, stop_checker=None):
    """테스트 모드에서 게시 직전 입력 완료 상태를 유지한 채 사용자가 브라우저 창 [X]를 닫을 때까지 대기.
    - 사용자가 창 [X]를 닫으면 정상 완료(True) 반환 -> 기존 블랙박스 녹화본(.webm) 저장·합본으로 자연스럽게 이어짐
    - 대기 중 강제 중지 또는 [이 플랫폼만 건너뛰기] 요청(stop_checker() == True) 시 InterruptedError 발생"""
    def _stopped():
        if stop_checker is None:
            return False
        try:
            return bool(stop_checker())
        except Exception:
            return False

    print(
        f"🧪 [테스트 확인 대기 - {label}] 입력 내용을 확인한 뒤 브라우저 창 [X]를 닫으면 다음 플랫폼으로 넘어갑니다.",
        flush=True,
    )
    if context is None:
        return True

    closed_flag = [False]
    try:
        context.on("close", lambda *_: closed_flag.__setitem__(0, True))
    except Exception:
        pass

    while True:
        if _stopped():
            msg = "테스트 확인 대기 중 중지/건너뛰기 요청이 감지되었습니다."
            print(f"🛑 [{label}] {msg}", flush=True)
            raise InterruptedError(f"{label} {msg}")

        if closed_flag[0]:
            print(f"✅ [테스트 확인 완료 - {label}] 브라우저 창이 닫혀 다음 플랫폼으로 이동합니다.", flush=True)
            return True

        try:
            pages = list(context.pages)
        except Exception as e:
            if _stopped():
                raise InterruptedError(f"{label} 테스트 확인 대기 중 중단됨") from e
            print(f"✅ [테스트 확인 완료 - {label}] 브라우저 창이 닫혀 다음 플랫폼으로 이동합니다.", flush=True)
            return True

        open_pages = [pg for pg in pages if not _is_page_closed_safely(pg)]
        if not open_pages:
            print(f"✅ [테스트 확인 완료 - {label}] 브라우저 창이 닫혀 다음 플랫폼으로 이동합니다.", flush=True)
            return True

        try:
            open_pages[0].wait_for_timeout(500)
        except Exception as e:
            if _stopped():
                raise InterruptedError(f"{label} 테스트 확인 대기 중 중단됨") from e
            if is_target_closed_error(e) or closed_flag[0]:
                print(f"✅ [테스트 확인 완료 - {label}] 브라우저 창이 닫혀 다음 플랫폼으로 이동합니다.", flush=True)
                return True
            time.sleep(0.5)


PLATFORM_LOGOUT_CONFIG = {
    "yt": {
        "label": "유튜브 쇼츠",
        "cookie_file": "youtube_token.json",
        "domains": (),
        "origins": (),
        "is_youtube": True,
    },
    "naver": {
        "label": "네이버 블로그·클립",
        "cookie_file": "naver_cookies.json",
        "domains": ("naver.com",),
        "origins": (
            "https://www.naver.com",
            "https://nid.naver.com",
            "https://blog.naver.com",
            "https://clipcreators.naver.com",
        ),
    },
    "clip": {
        "label": "네이버 블로그·클립",
        "cookie_file": "naver_cookies.json",
        "domains": ("naver.com",),
        "origins": (
            "https://www.naver.com",
            "https://nid.naver.com",
            "https://blog.naver.com",
            "https://clipcreators.naver.com",
        ),
    },
    "tt": {
        "label": "틱톡",
        "cookie_file": "tiktok_cookies.json",
        "domains": ("tiktok.com",),
        "origins": ("https://www.tiktok.com", "https://tiktok.com"),
    },
    "ig": {
        "label": "인스타그램",
        "cookie_file": "instagram_cookies.json",
        "domains": ("instagram.com",),
        "origins": ("https://www.instagram.com", "https://instagram.com"),
    },
    "pin": {
        "label": "핀터레스트",
        "cookie_file": "pinterest_cookies.json",
        "domains": ("pinterest.com", "pinterest.co.kr"),
        "origins": (
            "https://www.pinterest.com",
            "https://kr.pinterest.com",
            "https://www.pinterest.co.kr",
        ),
    },
    "fb": {
        "label": "페이스북(개인·매장)",
        "cookie_file": "facebook_cookies.json",
        "domains": ("facebook.com",),
        "origins": (
            "https://www.facebook.com",
            "https://business.facebook.com",
            "https://m.facebook.com",
            "https://facebook.com",
        ),
    },
    "fb_page": {
        "label": "페이스북(개인·매장)",
        "cookie_file": "facebook_cookies.json",
        "domains": ("facebook.com",),
        "origins": (
            "https://www.facebook.com",
            "https://business.facebook.com",
            "https://m.facebook.com",
            "https://facebook.com",
        ),
    },
}

_LOGOUT_PROFILE_LOCK = threading.Lock()


def logout_platform_session(platform_key):
    """특정 플랫폼의 로그인 쿠키 파일과 영구 크롬 프로필 내 해당 도메인 쿠키·스토리지만 완전히 제거.
    (타 플랫폼 로그인 세션과 유튜브 client_secret.json은 절대 건드리지 않음)"""
    key = str(platform_key or "").strip().lower()
    cfg = PLATFORM_LOGOUT_CONFIG.get(key)
    if not cfg:
        return {"ok": False, "msg": f"지원하지 않는 플랫폼 키입니다: {platform_key}"}

    label = cfg["label"]
    cookie_file = cfg["cookie_file"]
    domains = cfg["domains"]
    origins = cfg.get("origins") or ()

    # 1) 유튜브: youtube_token.json만 삭제 (client_secret.json 안전 유지)
    if cfg.get("is_youtube"):
        tok_path = get_auth_file(cookie_file)
        removed = False
        if os.path.exists(tok_path):
            try:
                os.remove(tok_path)
                removed = True
            except Exception as e:
                return {"ok": False, "msg": f"[{label}] 토큰 파일 삭제 실패: {e}"}
        msg = (
            f"[{label}] 로그아웃 완료! (youtube_token.json 삭제 · client_secret.json 유지)"
            if removed
            else f"[{label}] 이미 로그아웃 상태입니다. (client_secret.json 유지)"
        )
        return {
            "ok": True,
            "platform": key,
            "label": label,
            "removed_file": removed,
            "cleared_cookies": 0,
            "msg": msg,
        }

    # 2) Playwright 기반 플랫폼: auth_data 쿠키 JSON 파일 삭제 + 영구 크롬 프로필 내 해당 도메인 쿠키·스토리지 제거
    with _LOGOUT_PROFILE_LOCK:
        cpath = get_auth_file(cookie_file)
        removed_file = False
        if os.path.exists(cpath):
            try:
                os.remove(cpath)
                removed_file = True
            except Exception as e:
                return {"ok": False, "msg": f"[{label}] 쿠키 파일 삭제 실패: {e}"}

        cleared_cookies = 0
        profile_dir = get_chrome_profile_dir()
        has_profile_data = os.path.isdir(profile_dir) and any(
            name not in (".DS_Store", "SingletonLock", "SingletonCookie", "SingletonSocket")
            for name in os.listdir(profile_dir)
        )

        if has_profile_data and domains:
            try:
                from playwright.sync_api import sync_playwright

                with sync_playwright() as p:
                    ctx = launch_persistent_chromium(p, headless=True, restore_saved_cookies=False)
                    try:
                        all_cookies = ctx.cookies() or []
                        matched = [c for c in all_cookies if _domain_matches(c.get("domain"), domains)]
                        cleared_cookies = len(matched)

                        if matched:
                            target_doms = set()
                            for d in domains:
                                target_doms.add(d)
                                target_doms.add("." + d)
                            for c in matched:
                                d = (c.get("domain") or "").strip()
                                if d:
                                    target_doms.add(d)
                                    target_doms.add(d.lstrip("."))

                            domain_filter_supported = True
                            for d in target_doms:
                                try:
                                    ctx.clear_cookies(domain=d)
                                except TypeError:
                                    domain_filter_supported = False
                                    break
                                except Exception:
                                    pass

                            # 구버전 Playwright이거나 서브도메인 쿠키가 남은 경우 안전 필터링 폴백
                            remaining = [
                                c for c in (ctx.cookies() or [])
                                if _domain_matches(c.get("domain"), domains)
                            ]
                            if not domain_filter_supported or remaining:
                                keep = [
                                    c for c in (ctx.cookies() or [])
                                    if not _domain_matches(c.get("domain"), domains)
                                ]
                                ctx.clear_cookies()
                                if keep:
                                    ctx.add_cookies(keep)

                        # 해당 플랫폼 origin의 localStorage/IndexedDB/CacheStorage도 함께 제거
                        if origins:
                            pg = ctx.pages[0] if ctx.pages else ctx.new_page()
                            try:
                                cdp = ctx.new_cdp_session(pg)
                                for orig in origins:
                                    try:
                                        cdp.send(
                                            "Storage.clearDataForOrigin",
                                            {
                                                "origin": orig,
                                                "storageTypes": "cookies,local_storage,indexeddb,cache_storage,service_workers",
                                            },
                                        )
                                    except Exception:
                                        pass
                            except Exception:
                                pass
                    finally:
                        try:
                            ctx.close()
                        except Exception:
                            pass
                        cleanup_chrome_profile_locks()
            except Exception as e:
                print(f"⚠️ [{label}] 영구 크롬 프로필 쿠키 정리 중 경고 (쿠키 파일은 삭제됨): {e}", flush=True)

    return {
        "ok": True,
        "platform": key,
        "label": label,
        "removed_file": removed_file,
        "cleared_cookies": cleared_cookies,
        "msg": f"[{label}] 완전 로그아웃이 완료되었습니다. (쿠키 파일 및 브라우저 세션 초기화)",
    }
