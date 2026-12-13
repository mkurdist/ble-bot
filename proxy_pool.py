"""
مدیریت خودکار پروکسی برای ارسال به روبیکا (سرور رندر خارج از ایران است و روبیکا اتصال مستقیم را قبول نمی‌کند).

- کاندیدها: ۱) پروکسی‌های دستی (RUBIKA_PROXY)  ۲) فایل proxy_seed.csv  ۳) لیست‌های عمومی آنلاین (هر ۱۰ دقیقه تازه می‌شود)
- ترتیب اولویت: دستی ← کشورها به ترتیب PROXY_COUNTRIES (پیش‌فرض: ایران، ارمنستان و همسایه‌ها)
- هر کاندید قبل از استفاده با یک درخواست واقعی به botapi.rubika.ir سنجیده می‌شود؛ فقط پروکسیِ واقعاً کارا انتخاب می‌شود.
  بنابراین اگر روبیکا از یک کشور اتصال نگیرد، آن کشور خودبه‌خود رد می‌شود.
- پروکسی خراب برای مدتی کنار گذاشته می‌شود و پروکسی بعدی انتخاب می‌شود.
- TLS همیشه بررسی می‌شود (verify=True)؛ پروکسی نمی‌تواند محتوا یا توکن را بخواند، فقط می‌تواند قطع کند.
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
    """هر خط IP:PORT یا scheme://IP:PORT است؛ بقیه‌ی خط‌ها (کامنت و ...) نادیده گرفته می‌شود."""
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
                 check=None, fetch=None, test_url=TEST_URL, check_timeout=(6, 8), bad_ttl=1800,
                 workers=16, max_candidates=96, budget=60, cache_ttl=600):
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
        self.budget, self.cache_ttl = budget, cache_ttl
        self._check = check or self._default_check
        self._fetch = fetch or self._default_fetch
        self._cache = {}                    # url -> (زمان، متن)
        self._bad = {}                      # proxy -> زمان انقضای لیست سیاه
        self._current = None
        self._lock = threading.Lock()
        self.src_counts = {}
        self.last_search = {}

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
            log.warning("proxy source %s: %s", url.split("/")[-3:], type(e).__name__)
            text = ""
        self._cache[url] = (time.time(), text)
        return text

    # ---------- لیست سیاه ----------
    def _is_bad(self, px):
        exp = self._bad.get(px)
        if exp and exp > time.time():
            return True
        self._bad.pop(px, None)
        return False

    def _mark_bad(self, px):
        self._bad[px] = time.time() + self.bad_ttl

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
        out, seen = [], set()
        for u in self.manual:
            pool.insert(0, {"url": u if "://" in u else f"http://{u}", "iso": "*", "src": "manual",
                            "anon": "unknown", "uptime": 0.0, "latency": 0})
        for c in pool:
            if c["url"] in seen or self._is_bad(c["url"]):
                continue
            if c["url"].startswith("socks") and not _HAS_SOCKS:
                continue
            seen.add(c["url"])
            out.append(c)
        return out

    # ---------- انتخاب ----------
    def _search(self):
        t0 = time.time()
        cands = self.candidates()[: self.max_candidates]
        tested, found = 0, None
        for i in range(0, len(cands), self.workers):
            if time.time() - t0 > self.budget:
                break
            chunk = cands[i:i + self.workers]
            with ThreadPoolExecutor(max_workers=len(chunk)) as ex:
                futs = {ex.submit(self._check, c["url"]): idx for idx, c in enumerate(chunk)}
                good = []
                for f in as_completed(futs):
                    tested += 1
                    try:
                        if f.result():
                            good.append(futs[f])
                    except Exception:
                        pass
            if good:
                found = chunk[min(good)]            # بهترین اولویت بین موفق‌های این دسته
                break
            for c in chunk:
                self._mark_bad(c["url"])
        self.last_search = {"at": time.time(), "candidates": len(cands), "tested": tested,
                            "seconds": round(time.time() - t0, 1), "found": found["url"] if found else None,
                            "iso": found["iso"] if found else None}
        if found:
            log.info("پروکسی روبیکا انتخاب شد: %s (%s) پس از %d تست", found["url"], found["iso"], tested)
            return found["url"]
        log.warning("هیچ پروکسی کارایی برای روبیکا پیدا نشد (%d تست)", tested)
        return None

    def get(self):
        """پروکسی فعلی (در صورت نبود، جست‌وجو می‌کند). None یعنی چیزی پیدا نشد."""
        with self._lock:
            if self._current and not self._is_bad(self._current):
                return self._current
            self._current = self._search()
            return self._current

    def ok(self, px):
        self._bad.pop(px, None)

    def fail(self, px, err=None):
        log.warning("پروکسی روبیکا خراب شد: %s (%s)", px, type(err).__name__ if err else "-")
        self._mark_bad(px)
        with self._lock:
            if self._current == px:
                self._current = None

    def status(self):
        by_iso = {}
        for c in self.candidates():
            by_iso[c["iso"]] = by_iso.get(c["iso"], 0) + 1
        return {"current": self._current, "bad": sum(1 for p in list(self._bad) if self._is_bad(p)),
                "candidates": by_iso, "sources": dict(self.src_counts), "last_search": self.last_search,
                "socks_support": _HAS_SOCKS}
