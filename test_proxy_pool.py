"""تست آفلاین مکانیزم پروکسی (بدون شبکه): python3 -I test_proxy_pool.py"""
import os, re, sys, types
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import requests
from proxy_pool import ProxyPool, parse_lines

# ---- parse ----
t = "# comment\n1.1.1.1:80\nhttp://2.2.2.2:8080\nsocks5://3.3.3.3:1080\nجنک\n4.4.4.4:99999\n999.1.1.1:80\n"
p = parse_lines(t, "http", "IR")
assert [c["url"] for c in p] == ["http://1.1.1.1:80", "http://2.2.2.2:8080", "socks5h://3.3.3.3:1080"], p

# ---- منابع ساختگی: IR دو تا، AM یک، TR یک ----
FEED = {"IR": "10.0.0.1:80\n10.0.0.2:80", "AM": "20.0.0.1:80", "TR": "30.0.0.1:80"}
def fetch(url):
    m = re.search(r"/(?:countries/)?([A-Za-z]{2})/", url)
    return FEED.get(m.group(1).upper(), "") if m else ""
SRC = ["http|https://x.test/{CC}/data.txt"]
alive = set()
def check(px):
    return px.split("://")[1].split(":")[0] in alive

def pool(**kw):
    return ProxyPool("IR,AM,TR", sources=SRC, fetch=fetch, check=check, seed_path=None, workers=2, **kw)

# 1) ایران اولویت دارد
alive = {"10.0.0.2", "20.0.0.1", "30.0.0.1"}
pl = pool(); assert pl.get() == "http://10.0.0.2:80", pl.get()
# 2) پروکسی ایرانی خراب شد → بعدی (هنوز ایران نمونه‌ای ندارد؛ ارمنستان)
alive = {"20.0.0.1", "30.0.0.1"}; pl.fail("http://10.0.0.2:80", RuntimeError())
assert pl.get() == "http://20.0.0.1:80"
# 3) ارمنستان هم خراب شد → ترکیه
alive = {"30.0.0.1"}; pl.fail("http://20.0.0.1:80")
assert pl.get() == "http://30.0.0.1:80"
# 4) همه خراب → None (و بدون خطا)
alive = set(); pl.fail("http://30.0.0.1:80")
assert pl.get() is None
# 5) پروکسی فعلی سالم می‌ماند و دوباره تست نمی‌شود
alive = {"10.0.0.1"}; pl = pool(); assert pl.get() == "http://10.0.0.1:80"
calls = []; pl._check = lambda px: calls.append(px) or True
assert pl.get() == "http://10.0.0.1:80" and calls == []
# 6) دستی اولویت اول
alive = {"9.9.9.9", "10.0.0.1"}; pl = pool(manual="9.9.9.9:3128"); assert pl.get() == "http://9.9.9.9:3128"
# 7) seed: ردیف‌های ایران از فایل واقعی خوانده می‌شود
seed = os.path.join(os.path.dirname(os.path.abspath(__file__)), "proxy_seed.csv")
pl = ProxyPool("IR,AM,TR", sources=[], seed_path=seed, check=lambda px: px == "http://2.144.6.41:8118")
c = pl.candidates(); assert c[0]["iso"] == "IR" and any(x["url"] == "http://2.144.6.41:8118" for x in c), c[:3]
assert pl.get() == "http://2.144.6.41:8118"
assert all(x["iso"] in {"IR", "TR"} for x in pl.candidates())          # AM در seed نیست
# 8) منبعی که خطا بدهد کل جست‌وجو را نمی‌شکند
def bad_fetch(url): raise TimeoutError()
pl = ProxyPool("IR", sources=SRC, fetch=bad_fetch, check=lambda px: True, seed_path=None)
assert pl.get() is None

# ---- rb_http (کد واقعی از bot.py) با requests ساختگی ----
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.py"), encoding="utf-8").read()
code = src[src.index("def rb_proxy_on"):src.index("ORDER_MODE = env(")]
class P:
    def __init__(s): s.px = ["http://a:1", "http://b:1", "http://c:1"]; s.failed = []; s.okd = []
    def get(s): return s.px[0] if s.px else None
    def fail(s, px, e=None): s.failed.append(px); s.px.remove(px)
    def ok(s, px): s.okd.append(px)
def run(effects, idempotent):
    seq = list(effects)
    class R: pass
    def req(method, url, **kw):
        e = seq.pop(0)
        if isinstance(e, Exception): raise e
        return e
    ns = {"requests": types.SimpleNamespace(request=req, exceptions=requests.exceptions), "RB_POOL": P(),
          "RUBIKA_PROXY_MODE": "auto", "cfg": lambda k, d=None: d}
    exec(code, ns)
    try: return ns["rb_http"]("POST", "u", idempotent=idempotent), ns["RB_POOL"]
    except Exception as e: return e, ns["RB_POOL"]
E = requests.exceptions
r, pp = run([E.ProxyError(), E.ConnectTimeout(), "OK"], False); assert r == "OK" and pp.failed == ["http://a:1", "http://b:1"] and pp.okd == ["http://c:1"]
r, pp = run([E.ReadTimeout(), "OK"], False); assert isinstance(r, E.ReadTimeout) and len(pp.failed) == 1      # ارسال: تکرار نمی‌شود
r, pp = run([E.ReadTimeout(), "OK"], True); assert r == "OK"                                                   # آپلود: تکرار می‌شود
r, pp = run([E.ConnectionError(), "OK"], False); assert isinstance(r, E.ConnectionError)
r, pp = run([E.ProxyError()] * 3, True); assert isinstance(r, RuntimeError) and len(pp.failed) == 3

# ---- نگهداری پس‌زمینه: لیست سالم‌ها پر نگه داشته می‌شود و مرده‌ها جایگزین می‌شوند ----
alive = {"10.0.0.1", "10.0.0.2", "20.0.0.1", "30.0.0.1"}
pl = ProxyPool("IR,AM,TR", sources=SRC, fetch=fetch, check=check, seed_path=None, workers=2, min_good=2)
pl.maintain_once(); g = [x["url"] for x in pl.status()["good"]]; assert g == ["http://10.0.0.1:80", "http://10.0.0.2:80"], g
alive.discard("10.0.0.1"); pl.maintain_once()
g = [x["url"] for x in pl.status()["good"]]
assert "http://10.0.0.1:80" not in g and g[0] == "http://10.0.0.2:80" and len(g) >= 2, g
assert pl.get() == "http://10.0.0.2:80"

# ---- تلاش مجدد پلتفرم شکست‌خورده (کد واقعی از bot.py) ----
code = src[src.index("def _retry_failed"):src.index("def _do_post")]
sent, sleeps = [], []
def fake_publish(p, body, img, plats, done=None, batch="", source="", **kw):
    sent.append([x.name for x in plats]); r = dict(done or {})
    for x in plats: r[x.name] = len(sent) >= 2          # بار اول شکست، بار دوم موفق
    return r
ns = {"time": types.SimpleNamespace(sleep=lambda s: sleeps.append(s)), "publish": fake_publish,
      "log": types.SimpleNamespace(info=lambda *a: None, warning=lambda *a: None), "safe": str}
exec(code, ns)
N = lambda n: types.SimpleNamespace(name=n)
ns["_retry_failed"]({}, "b", None, [N("bale"), N("rubika")], {"bale": True, "rubika": False}, "s:x")
assert sent == [["rubika"], ["rubika"]] or sent == [["rubika"]], sent       # فقط روبیکا، و بعد از موفقیت متوقف
assert sleeps[0] == 150, sleeps

# ---- دکمه‌ی روشن/خاموش پروکسی (کد واقعی از bot.py) ----
def run_toggle(mode, cfgval):
    calls = []
    class P2:
        def get(s): calls.append("pool"); return "http://a:1"
        def fail(s, *a): pass
        def ok(s, px): pass
    def req(method, url, **kw): calls.append(("req", "proxies" in kw)); return "R"
    ns = {"requests": types.SimpleNamespace(request=req, exceptions=requests.exceptions), "RB_POOL": P2(),
          "RUBIKA_PROXY_MODE": mode, "cfg": lambda k, d=None: cfgval if k == "cfg_rb_proxy" else d}
    exec(src[src.index("def rb_proxy_on"):src.index("ORDER_MODE = env(")], ns)
    return ns["rb_http"]("POST", "u"), calls
assert run_toggle("auto", "1") == ("R", ["pool", ("req", True)])      # روشن: از راه پروکسی
assert run_toggle("auto", "0") == ("R", [("req", False)])             # خاموش: مستقیم و بدون دست‌زدن به پروکسی
assert run_toggle("off", "1") == ("R", [("req", False)])              # تنظیم سرور (env) اولویت دارد

# نگهدارنده وقتی خاموش است اسکن نمی‌کند و وقتی روشن شد دوباره شروع می‌کند
import threading, time as _t
alive = {"10.0.0.1"}; scans = []
pl = ProxyPool("IR", sources=SRC, fetch=fetch, check=lambda px: scans.append(px) or True, seed_path=None, workers=2, min_good=1)
flag = {"on": False}
th = threading.Thread(target=pl.maintain_forever, args=(0.05, lambda: flag["on"], 0), daemon=True); th.start()
_t.sleep(0.3); assert scans == [], scans
flag["on"] = True; _t.sleep(0.4); assert scans and pl._current, scans

# صفحه‌ی تنظیمات: دکمه و متن در سه حالت
sc = src[src.index("def screen_settings"):src.index("def screen_times")]
class Rubika: name = "rubika"
def screen(mode, cfgval, cur):
    out = {}
    ns = {"Rubika": Rubika, "PLATFORMS": [Rubika()], "RUBIKA_PROXY_MODE": mode, "re": re,
          "cfg": lambda k, d=None: cfgval if k == "cfg_rb_proxy" else d,
          "rb_proxy_on": lambda: mode != "off" and cfgval == "1", "RB_POOL": types.SimpleNamespace(_current=cur),
          "post_times": lambda: ["10:00"], "queue_gap": lambda: 10, "plat_enabled": lambda n: True,
          "fa": str, "B": lambda t, c: (t, c), "HOME": [("🏠", "m")],
          "show": lambda plat, chat, mid, text, rows: out.update(text=text, rows=rows)}
    exec(sc, ns); ns["screen_settings"](None, 1, 1)
    return out["text"], [c for row in out["rows"] for (_, c) in row]
txt, cb = screen("auto", "1", "http://5.63.9.218:10808"); assert "spx" in cb and "✅ روشن" in txt and "5.63.9.218" in txt
txt, cb = screen("auto", "1", None); assert "spx" in cb and "در حال پیدا کردن" in txt
txt, cb = screen("auto", "0", None); assert "spx" in cb and "اتصال مستقیم" in txt and "⏸ خاموش" in txt
txt, cb = screen("off", "1", None); assert "spx" not in cb and "🔒" in txt                      # قفل‌شده توسط env
print("همه‌ی تست‌ها موفق ✅")
