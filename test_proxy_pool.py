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
code = src[src.index("def rb_http"):src.index("ORDER_MODE = env(")]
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
          "RUBIKA_PROXY_MODE": "auto"}
    exec(code, ns)
    try: return ns["rb_http"]("POST", "u", idempotent=idempotent), ns["RB_POOL"]
    except Exception as e: return e, ns["RB_POOL"]
E = requests.exceptions
r, pp = run([E.ProxyError(), E.ConnectTimeout(), "OK"], False); assert r == "OK" and pp.failed == ["http://a:1", "http://b:1"] and pp.okd == ["http://c:1"]
r, pp = run([E.ReadTimeout(), "OK"], False); assert isinstance(r, E.ReadTimeout) and len(pp.failed) == 1      # ارسال: تکرار نمی‌شود
r, pp = run([E.ReadTimeout(), "OK"], True); assert r == "OK"                                                   # آپلود: تکرار می‌شود
r, pp = run([E.ConnectionError(), "OK"], False); assert isinstance(r, E.ConnectionError)
r, pp = run([E.ProxyError()] * 3, True); assert isinstance(r, E.ProxyError) and len(pp.failed) == 3
print("همه‌ی تست‌ها موفق ✅")
