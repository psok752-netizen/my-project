import glob
import os
import random
import shutil
import tempfile
import threading
import time
import undetected_chromedriver as uc
from selenium.webdriver.common.by import By

IS_LINUX = os.name != "nt"
PROXY_FILE = os.getenv("PROXY_FILE", "proxies.txt")
CHROME_PATH = os.getenv("CHROME_PATH", r"C:\Program Files\Google\Chrome\Application\chrome.exe")
CHROME_MAJOR_VERSION = os.getenv("CHROME_MAJOR_VERSION")
USE_HEADLESS = True if IS_LINUX else False

WATCH_RATIO = 0.85
MIN_WATCH_SECONDS = 25
MAX_WATCH_SECONDS = 180
MAX_ATTEMPT_DURATION_SECONDS = int(os.getenv("MAX_ATTEMPT_DURATION_SECONDS", "300"))
STALL_TOLERANCE_SECONDS = int(os.getenv("STALL_TOLERANCE_SECONDS", "20"))

DEVICE_PROFILES = [
    {
        "name": "Desktop Chrome",
        "is_mobile": False,
        "width": 1366,
        "height": 768,
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    },
    {
        "name": "Android Chrome",
        "is_mobile": True,
        "width": 412,
        "height": 915,
        "ua": "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36",
    },
    {
        "name": "iOS Chrome",
        "is_mobile": True,
        "width": 390,
        "height": 844,
        "ua": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/131.0.0.0 Mobile/15E148 Safari/604.1",
    },
]

driver_lock = threading.Lock()
cooldown_lock = threading.Lock()
file_lock = threading.Lock()
stats_lock = threading.Lock()

proxy_cooldowns = {}
proxy_stats = {}


def _sleep_or_stop(seconds, stop_event=None):
    if seconds <= 0:
        return bool(stop_event and stop_event.is_set())
    if stop_event:
        return stop_event.wait(seconds)
    time.sleep(seconds)
    return False


def _emit(log_fn, msg):
    if callable(log_fn):
        try:
            log_fn(msg)
            return
        except Exception:
            pass
    print(msg)


def _normalize_profile(profile_or_ua):
    if isinstance(profile_or_ua, dict):
        base = DEVICE_PROFILES[0].copy()
        base.update(profile_or_ua)
        return base
    if isinstance(profile_or_ua, str) and profile_or_ua.strip():
        return {
            "name": "Custom UA",
            "is_mobile": False,
            "width": 1366,
            "height": 768,
            "ua": profile_or_ua.strip(),
        }
    return random.choice(DEVICE_PROFILES)


def record_proxy_result(proxy, ok=True):
    with stats_lock:
        entry = proxy_stats.setdefault(proxy, {"ok": 0, "fail": 0})
        if ok:
            entry["ok"] += 1
        else:
            entry["fail"] += 1


def _proxy_weight(proxy):
    with stats_lock:
        entry = proxy_stats.get(proxy, {"ok": 0, "fail": 0})
    score = 1.0 + (entry["ok"] * 1.5) - (entry["fail"] * 0.75)
    return max(0.2, score)


def parse_proxy(raw_proxy):
    s = raw_proxy.strip()
    user = None
    password = None

    if "@" in s:
        creds, hostport = s.rsplit("@", 1)
        if ":" in creds:
            user, password = creds.split(":", 1)
    else:
        hostport = s

    if ":" not in hostport:
        raise ValueError(f"ទម្រង់ Proxy មិនត្រឹមត្រូវ៖ {raw_proxy}")

    host, port = hostport.rsplit(":", 1)
    return {
        "raw": s,
        "host": host.strip(),
        "port": port.strip(),
        "user": user,
        "pass": password,
    }


def create_proxy_auth_extension(ext_dir, host, port, user, password):
    os.makedirs(ext_dir, exist_ok=True)

    manifest_json = """
{
    "version": "1.0.0",
    "manifest_version": 2,
    "name": "Proxy Auth Extension",
    "permissions": [
        "proxy",
        "tabs",
        "unlimitedStorage",
        "storage",
        "<all_urls>",
        "webRequest",
        "webRequestBlocking"
    ],
    "background": {
        "scripts": ["background.js"]
    },
    "minimum_chrome_version": "22.0.0"
}
"""

    background_js = f"""
var config = {{
    mode: "fixed_servers",
    rules: {{
        singleProxy: {{
            scheme: "http",
            host: "{host}",
            port: parseInt({port})
        }},
        bypassList: ["localhost"]
    }}
}};

chrome.proxy.settings.set({{value: config, scope: "regular"}}, function() {{}});

function callbackFn(details) {{
    return {{
        authCredentials: {{
            username: "{user}",
            password: "{password}"
        }}
    }};
}}

chrome.webRequest.onAuthRequired.addListener(
    callbackFn,
    {{urls: ["<all_urls>"]}},
    ['blocking']
);
"""

    with open(os.path.join(ext_dir, "manifest.json"), "w", encoding="utf-8") as f:
        f.write(manifest_json.strip())

    with open(os.path.join(ext_dir, "background.js"), "w", encoding="utf-8") as f:
        f.write(background_js.strip())


def apply_device_profile(driver, profile):
    try:
        driver.set_window_size(profile["width"], profile["height"])
        driver.execute_cdp_cmd(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": profile["width"],
                "height": profile["height"],
                "deviceScaleFactor": 2.5 if profile["is_mobile"] else 1.0,
                "mobile": profile["is_mobile"],
            },
        )
        driver.execute_cdp_cmd(
            "Emulation.setTouchEmulationEnabled",
            {"enabled": profile["is_mobile"]},
        )
    except Exception:
        pass


def get_video_current_time(driver):
    try:
        val = driver.execute_script(
            """
            const v = document.querySelector('video');
            if (!v) return null;
            const t = v.currentTime;
            if (typeof t !== 'number' || !Number.isFinite(t) || t < 0) return null;
            return t;
            """
        )
        return float(val) if val is not None else None
    except Exception:
        return None


def is_ad_playing(driver):
    try:
        return bool(
            driver.execute_script(
                """
                const player = document.querySelector('#movie_player, ytd-player');
                if (!player) return false;
                const cls = player.className || '';
                if (cls.includes('ad-showing') || cls.includes('ad-interrupting')) return true;
                return Boolean(document.querySelector('.ytp-ad-player-overlay, .ytp-ad-module .ytp-ad-text'));
                """
            )
        )
    except Exception:
        return False


def ensure_video_playing(driver, thread_id, log_fn=None):
    try:
        played = driver.execute_script(
            """
            const videos = Array.from(document.querySelectorAll('video'));
            if (!videos.length) return false;
            let anyPlaying = false;
            for (const v of videos) {
                v.muted = true;
                if (v.paused) {
                    v.play().catch(() => {});
                }
                if (!v.paused && v.readyState >= 2) {
                    anyPlaying = true;
                }
            }
            return anyPlaying;
            """
        )
        if played:
            _emit(log_fn, f"▶️ [Thread {thread_id}] វីដេអូ YouTube កំពុង play ធម្មតា។")
    except Exception:
        pass


def get_video_duration(driver):
    try:
        duration = driver.execute_script(
            """
            const v = document.querySelector('video');
            if (!v) return null;
            const d = v.duration;
            if (typeof d !== 'number' || !Number.isFinite(d) || d <= 0) return null;
            return d;
            """
        )
        return float(duration) if duration is not None else None
    except Exception:
        return None


def compute_watch_time(driver, thread_id, log_fn=None):
    duration = get_video_duration(driver)
    if duration is None:
        fallback = random.randint(30, 60)
        _emit(log_fn, f"⏱️ [Thread {thread_id}] រកមិនឃើញ duration ច្បាស់ -> ប្រើ {fallback}s")
        return fallback

    target = duration * WATCH_RATIO + random.uniform(-5.0, 5.0)
    clamped = int(max(MIN_WATCH_SECONDS, min(MAX_WATCH_SECONDS, min(duration, target))))
    _emit(log_fn, f"⏱️ [Thread {thread_id}] ប្រវែងវីដេអូ: {duration:.1f}s -> កំណត់មើល {clamped}s")
    return clamped


def human_micro_scroll(driver):
    try:
        delta = random.choice([-150, -90, 90, 150, 220])
        driver.execute_script(f"window.scrollBy({{top: {delta}, behavior: 'smooth'}});")
    except Exception:
        pass


def cleanup_temp_artifacts(driver=None, ext_dir=None):
    if driver:
        try:
            driver.quit()
        except Exception:
            pass
        try:
            profile_dir = getattr(driver, "user_data_dir", None)
            if profile_dir and os.path.exists(profile_dir):
                shutil.rmtree(profile_dir, ignore_errors=True)
        except Exception:
            pass

    if ext_dir and os.path.exists(ext_dir):
        try:
            shutil.rmtree(ext_dir, ignore_errors=True)
        except Exception:
            pass

    temp_root = tempfile.gettempdir()
    patterns = [
        os.path.join(temp_root, "proxy_auth_t*"),
        os.path.join(temp_root, "scoped_dir*"),
        os.path.join(temp_root, ".com.google.Chrome*"),
    ]
    for pattern in patterns:
        for path in glob.glob(pattern):
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                elif os.path.isfile(path):
                    os.remove(path)
            except Exception:
                pass


def is_proxy_available(proxy):
    now = time.time()
    with cooldown_lock:
        return now >= proxy_cooldowns.get(proxy, 0)


def penalize_proxy(proxy, cooldown_seconds=900, reason="", log_fn=None):
    record_proxy_result(proxy, ok=False)
    with cooldown_lock:
        proxy_cooldowns[proxy] = time.time() + cooldown_seconds
    extra = f" ({reason})" if reason else ""
    _emit(log_fn, f"🧊 [Proxy Cooldown] ផ្អាក Proxy {proxy} រយៈពេល {cooldown_seconds} វិនាទី{extra}")


def skip_youtube_ads(driver, thread_id, log_fn=None):
    selectors = [
        "button.ytp-skip-ad-button",
        "button.ytp-ad-skip-button",
        "button.ytp-ad-skip-button-modern",
        ".ytp-ad-skip-button-container button",
    ]
    try:
        for css in selectors:
            buttons = driver.find_elements(By.CSS_SELECTOR, css)
            for btn in buttons:
                if btn.is_displayed() and btn.is_enabled():
                    driver.execute_script("arguments[0].click();", btn)
                    _emit(log_fn, f"⏭️ [Thread {thread_id}] បានចុច Skip Ad លើ YouTube!")
                    time.sleep(1)
                    return True

        xpath_btns = driver.find_elements(
            By.XPATH,
            "//button[contains(translate(., 'SKIP', 'skip'), 'skip') and contains(@class, 'ytp')]",
        )
        for btn in xpath_btns:
            if btn.is_displayed() and btn.is_enabled():
                driver.execute_script("arguments[0].click();", btn)
                _emit(log_fn, f"⏭️ [Thread {thread_id}] បានចុច Skip Ad (XPath)!")
                time.sleep(1)
                return True
    except Exception:
        pass
    return False


def dismiss_youtube_popups(driver, log_fn=None):
    button_texts = ["Accept all", "Reject all", "I agree", "No thanks", "Dismiss"]
    try:
        for label in button_texts:
            candidates = driver.find_elements(
                By.XPATH,
                f"//button[normalize-space()='{label}'] | //yt-button-shape//button[normalize-space()='{label}']",
            )
            for el in candidates:
                try:
                    if el.is_displayed():
                        driver.execute_script("arguments[0].click();", el)
                        _emit(log_fn, f"⏭️ [YouTube Modal] បានចុច '{label}'")
                        time.sleep(1)
                        return True
                except Exception:
                    continue
    except Exception:
        pass
    return False


def is_region_blocked(driver):
    try:
        current_url = (driver.current_url or "").lower()
        body_text = (driver.find_element(By.TAG_NAME, "body").text or "").lower()
        block_signals = [
            "this video is not available in your country",
            "video unavailable",
            "not available in your region",
        ]
        if any(sig in body_text for sig in block_signals) and len(driver.find_elements(By.TAG_NAME, "video")) == 0:
            return True
        if "consent.youtube.com" in current_url and "not available" in body_text:
            return True
        return False
    except Exception:
        return False


def has_page_error(driver):
    try:
        current_url = (driver.current_url or "").lower()
        title = (driver.title or "").lower()
        body_text = (driver.find_element(By.TAG_NAME, "body").text or "").lower()
        error_signals = [
            "err_empty_response",
            "this page isn’t working",
            "this page isn't working",
            "didn’t send any data",
            "didn't send any data",
            "err_connection_timed_out",
            "err_proxy_connection_failed",
            "err_tunnel_connection_failed",
            "err_name_not_resolved",
            "privacy error",
            "your connection is not private",
            "err_cert_",
        ]
        return (
            current_url.startswith("chrome-error://")
            or any(sig in title for sig in error_signals)
            or any(sig in body_text for sig in error_signals)
        )
    except Exception:
        return False


def looks_like_captcha(driver):
    try:
        current_url = (driver.current_url or "").lower()
        if any(sig in current_url for sig in ["/sorry", "/captcha", "verify", "challenge"]):
            return True
        videos = driver.find_elements(By.TAG_NAME, "video")
        body_text = (driver.find_element(By.TAG_NAME, "body").text or "").lower()
        strong_signals = [
            "unusual traffic from your computer network",
            "confirm you're not a bot",
            "verify to continue",
            "too many requests",
        ]
        if any(sig in body_text for sig in strong_signals):
            return True
        if len(videos) == 0 and ("captcha" in body_text or "security check" in body_text):
            return True
        return False
    except Exception:
        return False


def is_youtube_content_loaded(driver):
    try:
        current_url = (driver.current_url or "").lower()
        if not any(d in current_url for d in ["youtube.com", "youtu.be", "m.youtube.com"]):
            return False
        if len(driver.find_elements(By.TAG_NAME, "video")) > 0:
            return True
        if len(driver.find_elements(By.CSS_SELECTOR, "#movie_player, ytd-player")) > 0:
            return True
        body_text = (driver.find_element(By.TAG_NAME, "body").text or "").strip()
        return len(body_text) > 50
    except Exception:
        return False


def pick_next_proxy(file_path=PROXY_FILE, exclude=None):
    exclude = exclude or set()
    if not os.path.exists(file_path):
        return None

    with file_lock:
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                raw_proxies = [
                    line.strip()
                    for line in f
                    if line.strip() and not line.strip().startswith("#")
                ]
        except Exception as e:
            print(f"❌ មិនអាចអាន file '{file_path}' បានទេ៖ {e}")
            return None

    eligible = [p for p in raw_proxies if p not in exclude and is_proxy_available(p)]
    if not eligible:
        return None

    weights = [_proxy_weight(p) for p in eligible]
    return random.choices(eligible, weights=weights, k=1)[0]


def build_chrome_options(profile, ext_dir=None, host=None, port=None):
    options = uc.ChromeOptions()
    if USE_HEADLESS:
        options.add_argument("--headless=new")

    options.add_argument("--mute-audio")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument(f"user-agent={profile['ua']}")

    if ext_dir:
        options.add_argument(f"--load-extension={ext_dir}")
    elif host and port:
        options.add_argument(f"--proxy-server=http://{host}:{port}")

    if not IS_LINUX and os.path.exists(CHROME_PATH):
        options.binary_location = CHROME_PATH

    return options


def run_single_attempt(thread_id, video_url, profile, proxy, stop_event=None, log_fn=None):
    prof = _normalize_profile(profile)
    _emit(log_fn, f"🚀 [Thread {thread_id}] [{prof['name']}] Proxy: {proxy}")

    ext_dir = None
    driver = None
    attempt_start = time.monotonic()

    try:
        if _sleep_or_stop(0, stop_event):
            return "stopped"

        p = parse_proxy(proxy)
        if p["user"] and p["pass"]:
            ext_dir = tempfile.mkdtemp(prefix=f"proxy_auth_t{thread_id}_")
            create_proxy_auth_extension(ext_dir, p["host"], p["port"], p["user"], p["pass"])
            options = build_chrome_options(prof, ext_dir=ext_dir)
        else:
            options = build_chrome_options(prof, host=p["host"], port=p["port"])

        with driver_lock:
            if _sleep_or_stop(0, stop_event):
                return "stopped"
            kwargs = {"options": options, "use_subprocess": True}
            if CHROME_MAJOR_VERSION and CHROME_MAJOR_VERSION.isdigit():
                kwargs["version_main"] = int(CHROME_MAJOR_VERSION)
            driver = uc.Chrome(**kwargs)
            apply_device_profile(driver, prof)
            if _sleep_or_stop(random.uniform(2.5, 4.0), stop_event):
                return "stopped"

        driver.set_page_load_timeout(45)
        try:
            driver.get(video_url)
        except Exception as nav_err:
            _emit(log_fn, f"⏳ [Thread {thread_id}] load យឺត ({nav_err})...")

        for _ in range(5):
            if _sleep_or_stop(2.5, stop_event):
                return "stopped"
            if has_page_error(driver) or looks_like_captcha(driver) or is_region_blocked(driver):
                break
            if is_youtube_content_loaded(driver) and get_video_duration(driver) is not None:
                break

        if is_region_blocked(driver):
            penalize_proxy(proxy, cooldown_seconds=3600, reason="Region Blocked", log_fn=log_fn)
            return "retry"

        if has_page_error(driver):
            penalize_proxy(proxy, cooldown_seconds=600, reason="Page Error", log_fn=log_fn)
            return "retry"

        if looks_like_captcha(driver):
            penalize_proxy(proxy, cooldown_seconds=900, reason="CAPTCHA", log_fn=log_fn)
            return "retry"

        skip_youtube_ads(driver, thread_id, log_fn=log_fn)
        dismiss_youtube_popups(driver, log_fn=log_fn)
        ensure_video_playing(driver, thread_id, log_fn=log_fn)
        human_micro_scroll(driver)

        if _sleep_or_stop(2, stop_event):
            return "stopped"
        skip_youtube_ads(driver, thread_id, log_fn=log_fn)
        dismiss_youtube_popups(driver, log_fn=log_fn)

        if not is_youtube_content_loaded(driver):
            penalize_proxy(proxy, cooldown_seconds=300, reason="Incomplete Load", log_fn=log_fn)
            return "retry"

        watch_time = compute_watch_time(driver, thread_id, log_fn=log_fn)
        _emit(log_fn, f"📺 [Thread {thread_id}] មើល {watch_time}s...")

        elapsed = 0
        step = 5
        last_time = get_video_current_time(driver)
        last_progress_monotonic = time.monotonic()

        while elapsed < watch_time:
            if (time.monotonic() - attempt_start) > MAX_ATTEMPT_DURATION_SECONDS:
                _emit(log_fn, f"⌛ [Thread {thread_id}] លើសពេលកំណត់ attempt ({MAX_ATTEMPT_DURATION_SECONDS}s) -> បញ្ចប់ attempt")
                penalize_proxy(proxy, cooldown_seconds=300, reason="Attempt Timeout", log_fn=log_fn)
                return "retry"

            sleep_chunk = min(step, watch_time - elapsed)
            if _sleep_or_stop(sleep_chunk, stop_event):
                _emit(log_fn, f"🛑 [Thread {thread_id}] បានទទួលសញ្ញាបញ្ឈប់។")
                return "stopped"
            elapsed += sleep_chunk

            if is_region_blocked(driver):
                penalize_proxy(proxy, cooldown_seconds=3600, reason="Region Blocked", log_fn=log_fn)
                return "retry"

            if has_page_error(driver):
                penalize_proxy(proxy, cooldown_seconds=600, reason="Mid-watch Error", log_fn=log_fn)
                return "retry"

            if looks_like_captcha(driver):
                penalize_proxy(proxy, cooldown_seconds=900, reason="Mid-watch CAPTCHA", log_fn=log_fn)
                return "retry"

            skip_youtube_ads(driver, thread_id, log_fn=log_fn)
            dismiss_youtube_popups(driver, log_fn=log_fn)

            if elapsed % 10 == 0:
                ensure_video_playing(driver, thread_id, log_fn=log_fn)
            if elapsed % 15 == 0:
                human_micro_scroll(driver)

            cur_time = get_video_current_time(driver)
            now_mono = time.monotonic()
            if cur_time is not None and last_time is not None and cur_time > last_time + 0.3:
                last_progress_monotonic = now_mono
            elif not is_ad_playing(driver) and (now_mono - last_progress_monotonic) >= STALL_TOLERANCE_SECONDS:
                _emit(log_fn, f"⚠️ [Thread {thread_id}] វីដេអូមិនដើរទៅមុខ ({STALL_TOLERANCE_SECONDS}s) -> ប្តូរ proxy")
                penalize_proxy(proxy, cooldown_seconds=600, reason="Playback Stalled", log_fn=log_fn)
                return "retry"

            if cur_time is not None:
                last_time = cur_time

        record_proxy_result(proxy, ok=True)
        _emit(log_fn, f"✅ [Thread {thread_id}] រួចរាល់ជាមួយ Proxy {proxy}!")
        return "success"

    except Exception as e:
        _emit(log_fn, f"⚠️ [Thread {thread_id}] {e}")
        penalize_proxy(proxy, cooldown_seconds=300, reason="Exception/Timeout", log_fn=log_fn)
        return "retry"

    finally:
        cleanup_temp_artifacts(driver=driver, ext_dir=ext_dir)


def worker_slot(thread_id, video_url, profile, initial_proxy, max_retries=2, stop_event=None, log_fn=None):
    tried_proxies = set()
    current_proxy = initial_proxy

    for _ in range(max_retries + 1):
        if _sleep_or_stop(0, stop_event):
            return
        if not current_proxy:
            return

        tried_proxies.add(current_proxy)
        status = run_single_attempt(
            thread_id,
            video_url,
            profile,
            current_proxy,
            stop_event=stop_event,
            log_fn=log_fn,
        )
        if status in ("success", "stopped"):
            return

        next_proxy = pick_next_proxy(PROXY_FILE, exclude=tried_proxies)
        if not next_proxy:
            return
        current_proxy = next_proxy
        if _sleep_or_stop(random.uniform(3, 6), stop_event):
            return
