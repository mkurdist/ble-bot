"""
مدیریت خودکار پروکسی برای ارسال به روبیکا (سرور رندر خارج از ایران است و روبیکا اتصال مستقیم را قبول نمی‌کند).

- کاندیدها: ۱) پروکسی‌های دستی (RUBIKA_PROXY)  ۲) لیست‌های عمومی آنلاین (هر ۱۰ دقیقه تازه می‌شود)  ۳) فایل proxy_seed.csv
- ترتیب اولویت: دستی ← کشورها به ترتیب PROXY_COUNTRIES (پیش‌فرض: ایران، ارمنستان و همسایه‌ها)
- هر کاندید با یک درخواست واقعی به botapi.rubika.ir سنجیده می‌شود؛ فقط پروکسیِ واقعاً کارا وارد «لیست سالم‌ها» می‌شود.
- پروکسی رایگان عمرش کوتاه است؛ پس یک ترد پس‌زمینه (maintain_forever) همیشه چند پروکسی سالم آماده نگه می‌دارد
  و سالم‌ها را مرتب دوباره می‌سنجد. در لحظه‌ی ارسال فقط یکی از سالم‌ها برداشته می‌شود (بدون انتظار).
- پروکسی خراب برای مدتی کنار گذاشته می‌شود و بعدی جایگزین می‌شود.
- TLS همیشه بررسی می‌شود (verify=True)؛ پروکسی نمی‌تواند محتوا یا توکن را بخواند، فقط می‌تواند ترافیک را قطع کند.
"""
import csv
import importlib.util
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

log = logging.getLogger("proxy")

TEST_URL = "https://botapi.rubika.ir/"
DEFAULT_COUNTRIES = "IR,AM,AZ,TR,IQ,TM,AF,PK"          # ایران، ارمنستان، آذربایجان، ترکیه، عراق، ترکمنستان، افغانستان، پاکستان
DEFAULT_SOURCES = [                                    # «پروتکل پیش‌فرض|آدرس»؛ {CC} حروف بزرگ و {cc} حروف کوچک کد کشور
    "http|https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/countries/{CC}/data.txt",
    "http|https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/by-country/{cc}/http.txt",
    "socks5h|https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/by-country/{cc}/socks5.txt",
]
_LINE = re.compile(r"^\s*(?:(https?|socks4a?|socks5h?)://)?(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})\b")
_SCHEME_FIX = {"socks5": "socks5h", "socks4": "socks4a"}     # دی‌ان‌اس را خود پروکسی حل کند
_ANON = {"elite": 0, "anonymous": 1, "unknown": 1, "": 1, "transparent": 2}
_HAS_SOCKS = importlib.util.find_spec("socks") is not None


def split_list(text):
    return [x for x in re.split(r"[\s,]+", text or "") if x]


def parse_lines(text, default_scheme, iso, src="online"):
    """هر خط IP:PORT یا scheme://IP:PORT است؛ بقیه‌ی خط‌ها (کامنت، IP یا پورت نامعتبر و ...) نادیده گرفته می‌شود."""
    out = []
    for line in (text or "").splitlines():
        m = _LINE.match(line)
        if not m or int(m.group(3)) > 65535 or any(int(x) > 255 for x in m.group(2).split(".")):
            continue
        scheme = _SCHEME_FIX.get((m.group(1) or default_scheme).lower(), (m.group(1) or default_scheme).lower())
        out.append({"url": f"{scheme}://{m.group(2)}:{m.group(3)}", "iso": iso, "src": src,
                    "anon": "unknown", "uptime": 0.0, "latency": 99999})
    return out


def load_seed(path, countries):
    """فایل CSV خروجی Databay (ستون‌های iso, proxy_url, anonymity, latency_ms, uptime_pct, requires_loose_proxy_tls)."""
    out = []
    if not path:
        return out
    try:
        with open(path, encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                iso = (r.get("iso") or "").upper()
                url = (r.get("proxy_url") or "").strip()
                if iso not in countries or not url or (r.get("requires_loose_proxy_tls") or "").lower() == "true":
                    continue
                scheme, _, rest = url.partition("://")
                scheme = _SCHEME_FIX.get(scheme.lower(), scheme.lower())
                try:
                    up, lat = float(r.get("uptime_pct") or 0), int(float(r.get("latency_ms") or 99999))
                except ValueError:
                    up, lat = 0.0, 99999
                out.append({"url": f"{scheme}://{rest}", "iso": iso, "src": "seed",
                            "anon": (r.get("anonymity") or "unknown").lower(), "uptime": up, "latency": lat})
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("seed: %s", type(e).__name__)
    return out


class ProxyPool:
    def __init__(self, countries=DEFAULT_COUNTRIES, sources=None, seed_path=None, manual="",
                 check=None, fetch=None, test_url=TEST_URL, check_timeout=(5, 7), bad_ttl=1800,
                 workers=32, max_candidates=160, budget=75, cache_ttl=600, min_good=3):
        self.countries = [c.upper() for c in (split_list(countries) if isinstance(countries, str) else countries)]
        self.sources = []
        for s in (DEFAULT_SOURCES if sources is None else sources):
            scheme, _, url = s.partition("|")
            if url:
                self.sources.append((scheme.strip().lower(), url.strip()))
        self.seed = load_seed(seed_path, set(self.countries))
        self.manual = split_list(manual)
        self.test_url, self.check_timeout = test_url, check_timeout
        self.bad_ttl, self.workers, self.max_candidates = bad_ttl, workers, max_candidates
        self.budget, self.cache_ttl, self.min_good = budget, cache_ttl, min_good
        self._check = check or self._default_check
        self._fetch = fetch or self._default_fetch
        self._cache = {}                    # آدرس منبع -> (زمان، متن)
        self._bad = {}                      # proxy -> زمان انقضای لیست سیاه
        self._good = []                     # [{url, iso, at}] به ترتیب اولویت؛ فقط پروکسی‌های سنجیده‌شده
        self._state = threading.Lock()      # دسترسی کوتاه به _good/_bad
        self._scan_lock = threading.Lock()  # فقط یک جست‌وجو در هر لحظه
        self.src_counts = {}
        self.last_search = {}

    @property
    def _current(self):
        with self._state:
            return self._good[0]["url"] if self._good else None

    # ---------- شبکه ----------
    def _default_check(self, url):
        r = requests.get(self.test_url, proxies={"http": url, "https": url}, timeout=self.check_timeout)
        return r.status_code < 500

    @staticmethod
    def _default_fetch(url):
        r = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0 (compatible; CitySofalBot/1.0)"})
        return r.text if r.status_code == 200 else ""

    def _get_text(self, url):
        hit = self._cache.get(url)
        if hit and time.time() - hit[0] < self.cache_ttl:
            return hit[1]
        try:
            text = self._fetch(url)
        except Exception as e:
            log.warning("proxy source %s: %s", "/".join(url.split("/")[-3:]), type(e).__name__)
            text = ""
        self._cache[url] = (time.time(), text)
        return text

    def _safe_check(self, url):
        try:
            return bool(self._check(url))
        except Exception:
            return False

    # ---------- لیست سیاه / سالم ----------
    def _is_bad(self, px):
        exp = self._bad.get(px)
        if exp and exp > time.time():
            return True
        self._bad.pop(px, None)
        return False

    def _rank(self, iso):
        return -1 if iso == "*" else (self.countries.index(iso) if iso in self.countries else 99)

    def _purge(self):                       # باید زیر _state صدا زده شود
        self._good = [g for g in self._good if not self._is_bad(g["url"])]

    def _add_good(self, c):
        with self._state:
            if all(g["url"] != c["url"] for g in self._good):
                self._good.append({"url": c["url"], "iso": c["iso"], "at": time.time()})
                self._good.sort(key=lambda g: (self._rank(g["iso"]), g["at"]))

    # ---------- کاندیدها ----------
    def candidates(self):
        pool = []
        for iso in self.countries:
            for scheme, tpl in self.sources:
                url = tpl.format(CC=iso.upper(), cc=iso.lower())
                items = parse_lines(self._get_text(url), scheme, iso)
                self.src_counts[url] = len(items)
                pool += items
        pool += self.seed
        rank = {c: i for i, c in enumerate(self.countries)}
        pool.sort(key=lambda c: (rank.get(c["iso"], 99), 0 if c["src"] == "online" else 1,
                                 _ANON.get(c["anon"], 1), -c["uptime"], c["latency"]))
        for u in reversed(self.manual):
            pool.insert(0, {"url": u if "://" in u else f"http://{u}", "iso": "*", "src": "manual",
                            "anon": "unknown", "uptime": 0.0, "latency": 0})
        out, seen = [], set()
        with self._state:
            good_urls = {g["url"] for g in self._good}
        for c in pool:
            if c["url"] in seen or c["url"] in good_urls or self._is_bad(c["url"]):
                continue
            if c["url"].startswith("socks") and not _HAS_SOCKS:
                continue
            seen.add(c["url"])
            out.append(c)
        return out

    # ---------- جست‌وجو (باید زیر _scan_lock صدا زده شود) ----------
    def _scan(self, want):
        t0 = time.time()
        cands = self.candidates()[: self.max_candidates]
        tested, found = 0, []
        for i in range(0, len(cands), self.workers):
            if time.time() - t0 > self.budget:
                break
            chunk = cands[i:i + self.workers]
            ok = set()
            with ThreadPoolExecutor(max_workers=len(chunk)) as ex:
                futs = {ex.submit(self._safe_check, c["url"]): idx for idx, c in enumerate(chunk)}
                for f in as_completed(futs):
                    tested += 1
                    if f.result():
                        ok.add(futs[f])
            for idx, c in enumerate(chunk):
                if idx in ok:
                    self._add_good(c)
                    found.append(c)
                else:
                    with self._state:
                        self._bad[c["url"]] = time.time() + self.bad_ttl
            if len(found) >= want:
                break
        self.last_search = {"at": time.time(), "candidates": len(cands), "tested": tested,
                            "seconds": round(time.time() - t0, 1), "found": [c["url"] for c in found]}
        if found:
            log.info("پروکسی سالم روبیکا: %s (پس از %d تست، %.0f ثانیه)",
                     ", ".join(f"{c['url']}[{c['iso']}]" for c in found), tested, time.time() - t0)
        else:
            log.warning("هیچ پروکسی کارایی برای روبیکا پیدا نشد (%d تست)", tested)
        return found

    # ---------- API ----------
    def get(self):
        """بهترین پروکسی سالم. معمولاً فوری است؛ اگر لیست سالم‌ها خالی باشد جست‌وجو می‌کند. None یعنی چیزی پیدا نشد."""
        with self._state:
            self._purge()
            if self._good:
                return self._good[0]["url"]
        with self._scan_lock:
            with self._state:
                self._purge()
                if self._good:
                    return self._good[0]["url"]
            self._scan(1)
        with self._state:
            return self._good[0]["url"] if self._good else None

    def ok(self, px):
        with self._state:
            self._bad.pop(px, None)

    def fail(self, px, err=None):
        log.warning("پروکسی روبیکا خراب شد: %s (%s)", px, type(err).__name__ if err else "-")
        with self._state:
            self._bad[px] = time.time() + self.bad_ttl
            self._good = [g for g in self._good if g["url"] != px]

    def maintain_once(self):
        """سالم‌های فعلی را دوباره می‌سنجد و اگر کمتر از min_good بود، پروکسی تازه پیدا می‌کند."""
        with self._scan_lock:
            with self._state:
                current = [g["url"] for g in self._good]
            if current:
                with ThreadPoolExecutor(max_workers=len(current)) as ex:
                    res = dict(zip(current, ex.map(self._safe_check, current)))
                for u, alive in res.items():
                    if not alive:
                        self.fail(u)
            with self._state:
                missing = self.min_good - len(self._good)
            if missing > 0:
                self._scan(missing)

    def maintain_forever(self, interval=120, enabled=None, first_delay=3):
        """enabled: تابعی که False برگرداند (مثلاً دکمه‌ی خاموش در پنل)، نگهداری موقتاً متوقف می‌شود."""
        time.sleep(first_delay)
        while True:
            try:
                if enabled is None or enabled():
                    self.maintain_once()
            except Exception as e:
                log.warning("proxy maintain: %s", type(e).__name__)
            time.sleep(interval)

    def status(self):
        by_iso = {}
        for c in self.candidates():
            by_iso[c["iso"]] = by_iso.get(c["iso"], 0) + 1
        with self._state:
            good = [dict(g) for g in self._good]
            bad = sum(1 for p in list(self._bad) if self._is_bad(p))
        return {"good": good, "bad": bad, "candidates": by_iso, "sources": dict(self.src_counts),
                "last_search": self.last_search, "socks_support": _HAS_SOCKS}
