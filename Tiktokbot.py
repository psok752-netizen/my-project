import glob
import os
import random
import shutil
import tempfile
import threading
import time
import undetected_chromedriver as uc
from selenium.webdriver.common.by import By

PROXY_FILE = "proxies.txt"
CHROME_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
USE_HEADLESS = False  # ដាក់ False លើ Windows ដើម្បីកាត់បន្ថយ headless detection និងងាយមើល

driver_lock = threading.Lock()
cooldown_lock = threading.Lock()
file_lock = threading.Lock()
proxy_cooldowns = {}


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


def ensure_video_playing(driver, thread_id):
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
            print(f"▶️ [Thread {thread_id}] វីដេអូកំពុង play ធម្មតា។")
    except Exception:
        pass


def human_micro_scroll(driver):
    try:
        delta = random.choice([-120, 120, 180, 240])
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


def penalize_proxy(proxy, cooldown_seconds=900, reason=""):
    with cooldown_lock:
        proxy_cooldowns[proxy] = time.time() + cooldown_seconds
    extra = f" ({reason})" if reason else ""
    print(f"🧊 [Proxy Cooldown] ផ្អាក Proxy {proxy} រយៈពេល {cooldown_seconds} វិនាទី{extra}")


def dismiss_login_modal(driver):
    try:
        candidates = driver.find_elements(By.XPATH, "//*[normalize-space(text())='Skip']")
        for el in candidates:
            try:
                if el.is_displayed():
                    driver.execute_script("arguments[0].click();", el)
                    print("⏭️ [Modal] បានចុច 'Skip' លើផ្ទាំង Log in to TikTok")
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
        body_text = ""
        try:
            body_text = (driver.find_element(By.TAG_NAME, "body").text or "").lower()
        except Exception:
            pass

        if "/hk/about" in current_url or "discontinued operating tiktok" in body_text:
            return True
        return False
    except Exception:
        return False


def has_page_error(driver):
    try:
        current_url = (driver.current_url or "").lower()
        title = (driver.title or "").lower()
        body_text = ""
        try:
            body_text = (driver.find_element(By.TAG_NAME, "body").text or "").lower()
        except Exception:
            pass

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

        if current_url.startswith("chrome-error://"):
            return True
        if any(sig in title for sig in error_signals):
            return True
        if any(sig in body_text for sig in error_signals):
            return True
        return False
    except Exception:
        return False


def looks_like_captcha(driver):
    try:
        current_url = (driver.current_url or "").lower()
        url_signals = ["/captcha", "verify", "challenge"]
        if any(sig in current_url for sig in url_signals):
            return True

        videos = driver.find_elements(By.TAG_NAME, "video")
        body_text = ""
        try:
            body_text = (driver.find_element(By.TAG_NAME, "body").text or "").lower()
        except Exception:
            pass

        strong_text_signals = [
            "drag the slider",
            "verify to continue",
            "unusual traffic",
            "too many requests",
        ]
        if any(sig in body_text for sig in strong_text_signals):
            return True

        if len(videos) == 0 and ("captcha verification" in body_text or "security check" in body_text):
            return True

        return False
    except Exception:
        return False


def is_tiktok_content_loaded(driver):
    try:
        videos = driver.find_elements(By.TAG_NAME, "video")
        if len(videos) > 0:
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
    return random.choice(eligible)


def run_single_attempt(thread_id, video_url, agent, proxy):
    print(f"🚀 [Thread {thread_id}] ចាប់ផ្តើមលើ Windows ជាមួយ Proxy: {proxy}")

    ext_dir = None
    driver = None
    try:
        p = parse_proxy(proxy)
        options = uc.ChromeOptions()
        if USE_HEADLESS:
            options.add_argument("--headless=new")

        options.add_argument("--mute-audio")
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_argument("--no-first-run")
        options.add_argument("--no-default-browser-check")
        options.add_argument(f"user-agent={agent}")

        if p["user"] and p["pass"]:
            ext_dir = tempfile.mkdtemp(prefix=f"proxy_auth_t{thread_id}_")
            create_proxy_auth_extension(ext_dir, p["host"], p["port"], p["user"], p["pass"])
            options.add_argument(f"--load-extension={ext_dir}")
        else:
            options.add_argument(f"--proxy-server=http://{p['host']}:{p['port']}")

        if os.path.exists(CHROME_PATH):
            options.binary_location = CHROME_PATH

        with driver_lock:
            print(f"🛠️ [Thread {thread_id}] កំពុងបើក Chrome...")
            driver = uc.Chrome(options=options, use_subprocess=True)
            time.sleep(random.uniform(3.5, 5.5))

        driver.set_page_load_timeout(45)
        try:
            driver.get(video_url)
        except Exception as nav_err:
            print(f"⏳ [Thread {thread_id}] ការ load យឺតបន្តិច ({nav_err}) កំពុងពិនិត្យមើលទំព័រ...")

        # រង់ចាំឱ្យ content load បន្តិចម្តងៗរហូតដល់ ~12s
        for _ in range(4):
            time.sleep(3)
            if has_page_error(driver) or looks_like_captcha(driver) or is_region_blocked(driver):
                break
            if is_tiktok_content_loaded(driver):
                break

        if is_region_blocked(driver):
            print(f"🌍 [Thread {thread_id}] Proxy {proxy} ជាប់ Region Blocked (មិនគាំទ្រ TikTok)!")
            penalize_proxy(proxy, cooldown_seconds=3600, reason="Region Blocked")
            return "retry"

        if has_page_error(driver):
            print(f"🚫 [Thread {thread_id}] ទំព័រ Error លើ Proxy {proxy}!")
            penalize_proxy(proxy, cooldown_seconds=600, reason="Page Error")
            return "retry"

        if looks_like_captcha(driver):
            print(f"🛑 [Thread {thread_id}] ជួប CAPTCHA លើ Proxy {proxy}!")
            penalize_proxy(proxy, cooldown_seconds=900, reason="CAPTCHA")
            return "retry"

        dismiss_login_modal(driver)
        ensure_video_playing(driver, thread_id)
        human_micro_scroll(driver)

        time.sleep(2)
        dismiss_login_modal(driver)
        time.sleep(1)

        if not is_tiktok_content_loaded(driver):
            print(f"⏳ [Thread {thread_id}] ទំព័រមិនទាន់ load content ពេញលេញលើ Proxy {proxy}!")
            penalize_proxy(proxy, cooldown_seconds=300, reason="Incomplete Load")
            return "retry"

        watch_time = random.randint(30, 60)
        print(f"🎵 [Thread {thread_id}] កំពុងមើលវីដេអូ រង់ចាំ {watch_time} វិនាទី...")

        elapsed = 0
        step = 5
        while elapsed < watch_time:
            time.sleep(min(step, watch_time - elapsed))
            elapsed += step

            if is_region_blocked(driver):
                penalize_proxy(proxy, cooldown_seconds=3600, reason="Region Blocked")
                return "retry"

            if has_page_error(driver):
                penalize_proxy(proxy, cooldown_seconds=600, reason="Mid-watch Error")
                return "retry"

            if looks_like_captcha(driver):
                penalize_proxy(proxy, cooldown_seconds=900, reason="Mid-watch CAPTCHA")
                return "retry"

            dismiss_login_modal(driver)
            if elapsed % 10 == 0:
                ensure_video_playing(driver, thread_id)
            if elapsed % 15 == 0:
                human_micro_scroll(driver)

        print(f"✅ [Thread {thread_id}] បញ្ចប់ការមើលដោយជោគជ័យជាមួយ Proxy {proxy}!")
        return "success"

    except Exception as e:
        print(f"⚠️ [Thread {thread_id}] មានបញ្ហា៖ {e}")
        penalize_proxy(proxy, cooldown_seconds=300, reason="Exception/Timeout")
        return "retry"

    finally:
        cleanup_temp_artifacts(driver=driver, ext_dir=ext_dir)


def worker_slot(thread_id, video_url, agent, initial_proxy, max_retries=2):
    tried_proxies = set()
    current_proxy = initial_proxy

    for attempt in range(max_retries + 1):
        if not current_proxy:
            print(f"⚠️ [Thread {thread_id}] គ្មាន Proxy ថ្មីសម្រាប់សាកបន្តទេ។")
            return

        tried_proxies.add(current_proxy)
        status = run_single_attempt(thread_id, video_url, agent, current_proxy)

        if status == "success":
            return

        if attempt < max_retries:
            next_proxy = pick_next_proxy(PROXY_FILE, exclude=tried_proxies)
            if next_proxy:
                print(f"🔁 [Thread {thread_id}] សាកល្បង Proxy ថ្មី ({next_proxy}) ជំនួស...")
                current_proxy = next_proxy
                time.sleep(random.uniform(3, 6))
            else:
                print(f"ℹ️ [Thread {thread_id}] អស់ Proxy ទំនេរក្នុងជុំនេះហើយ។")
                return


if __name__ == "__main__":
    target_video = "https://www.tiktok.com/@tv_ai0/video/7713557844703956232?is_from_webapp=1&sender_device=pc"
    total_threads = 3  # ស្ថិរភាពជាង 4 លើ Chrome 158 + វីដេអូ TikTok
    round_count = 1
    backoff_delay = 10

    user_agents_pool = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    ]

    while True:
        print(f"\n⚡🔄⚡ ================== ជុំទី {round_count} (Windows) ================== ⚡🔄⚡")

        if not os.path.exists(PROXY_FILE):
            print(f"❌ រកមិនឃើញ file '{PROXY_FILE}' ទេ! រង់ចាំ ៣០ វិនាទី...")
            time.sleep(30)
            continue

        initial_proxies = []
        used_in_init = set()
        for _ in range(total_threads):
            p = pick_next_proxy(PROXY_FILE, exclude=used_in_init)
            if p:
                initial_proxies.append(p)
                used_in_init.add(p)

        if initial_proxies:
            print(f"🎯 ចាប់ផ្តើមជុំជាមួយ {len(initial_proxies)} Proxies: {initial_proxies}")
            threads_list = []

            for i, proxy in enumerate(initial_proxies):
                t = threading.Thread(
                    target=worker_slot,
                    args=(i + 1, target_video, user_agents_pool[i % len(user_agents_pool)], proxy, 2),
                )
                threads_list.append(t)
                t.start()
                time.sleep(random.uniform(6, 10))

            for t in threads_list:
                t.join()

            still_available = pick_next_proxy(PROXY_FILE, exclude=set())
            if not still_available:
                backoff_delay = min(backoff_delay * 2, 180)
                print(f"⏳ Proxy ជាប់ច្រើន — សម្រាក {backoff_delay} វិនាទី...")
                time.sleep(backoff_delay)
            else:
                backoff_delay = 10
                print("⏳ សម្រាក ១០ វិនាទី មុនជុំបន្ទាប់...")
                time.sleep(10)

            round_count += 1
        else:
            print("⏳ គ្មាន Proxy ទំនេរទេ — រង់ចាំ ៣០ វិនាទី...")
            time.sleep(30)