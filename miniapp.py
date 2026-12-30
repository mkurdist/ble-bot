"""Isolated Telegram Mini App for City Sofal. Uses bot.py services without changing bot workflows."""
import hashlib, hmac, json, os, time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl
from flask import Blueprint, request, jsonify, Response

mini = Blueprint('miniapp', __name__)
BASE = Path(__file__).resolve().parent


def core():
    import bot
    return bot


def error(message, code=400):
    return jsonify(ok=False, error=str(message)), code


def authorized():
    b = core()
    raw = request.headers.get('X-Telegram-Init-Data', '')
    if not raw or not os.getenv('TELEGRAM_TOKEN'):
        return None
    try:
        data = dict(parse_qsl(raw, keep_blank_values=True))
        received = data.pop('hash', '')
        if not received:
            return None
        check = '\n'.join(f'{k}={v}' for k, v in sorted(data.items()))
        secret = hmac.new(b'WebAppData', os.getenv('TELEGRAM_TOKEN').encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, received):
            return None
        if int(data.get('auth_date', '0')) < time.time() - 86400:
            return None
        user = json.loads(data.get('user', '{}'))
        uid = str(user.get('id', ''))
        admins = b._ids('ADMIN_USER_IDS_TELEGRAM')
        if not uid or uid not in admins:
            return None
        return uid
    except Exception:
        return None


@mini.before_request
def guard():
    if request.endpoint == 'miniapp.page':
        return None
    uid = authorized()
    if not uid:
        return error('احراز هویت تلگرام نامعتبر است یا این حساب دسترسی ادمین ندارد.', 401)
    request.admin_uid = uid


@mini.get('/miniapp')
def page():
    return Response((BASE / 'miniapp.html').read_text(encoding='utf-8'), mimetype='text/html; charset=utf-8')


@mini.get('/api/miniapp/bootstrap')
def bootstrap():
    b=core()
    products=b.count_rows(b.T,{})
    active=b.count_rows(b.T,{'active':'eq.true'})
    q={}
    for st in ('pending','processing','failed','done'):
        q[st]=b.count_rows('post_queue',{'status':f'eq.{st}'})
    return jsonify(ok=True, user={'id':request.admin_uid}, schema_ok=b.SCHEMA_OK,
                   status={'products':products,'active_products':active,'queue':q,'platforms':[{'name':p.name,'enabled':b.plat_enabled(p.name)} for p in b.PLATFORMS],
                           'post_times':b.post_times(),'queue_gap':b.queue_gap(),'ai_best':b.cfg('cfg_ai_best','0')=='1','cycle':b.status_text()})


@mini.get('/api/miniapp/products')
def products():
    b=core(); page=max(0,int(request.args.get('page',0))); limit=min(50,max(1,int(request.args.get('limit',20))))
    f=request.args.get('filter','all'); q=request.args.get('q','').strip()
    params={'select':'*','order':'name.asc','limit':limit,'offset':page*limit}
    if f=='active': params['active']='eq.true'
    elif f=='inactive': params['active']='eq.false'
    if q: params['name']=f"ilike.*{b.clean_q(q)}*"
    r=b.sb('GET',b.T,params,prefer='count=exact')
    if not r.ok:return error(r.text,502)
    return jsonify(ok=True,items=r.json() or [],total=b._total(r),page=page)


@mini.post('/api/miniapp/products')
def add_product():
    b=core(); data=request.get_json(force=True); link=(data.get('url') or '').strip()
    if not link:return error('لینک محصول الزامی است')
    try:
        row=b.fetch_by_link(link); b.upsert_rows([row]); b.alog(request.admin_uid,'افزودن/به‌روزرسانی محصول',row.get('name',''))
        return jsonify(ok=True,product=row)
    except Exception as e:return error(e)


@mini.patch('/api/miniapp/products/<int:pid>')
def update_product(pid):
    b=core(); d=request.get_json(force=True); patch={}
    for k in ('name','image_url','permalink','active'):
        if k in d: patch[k]=d[k]
    if not patch:return error('تغییری ارسال نشده')
    r=b.sb('PATCH',b.T,{'product_id':f'eq.{pid}'},patch,'return=representation')
    if not r.ok:return error(r.text,502)
    b.alog(request.admin_uid,'ویرایش محصول',f'{pid}: {list(patch)}')
    return jsonify(ok=True,product=(r.json() or [None])[0])


@mini.delete('/api/miniapp/products/<int:pid>')
def delete_product(pid):
    b=core()
    try:b.delete_product(pid,request.admin_uid);return jsonify(ok=True)
    except Exception as e:return error(e)


@mini.post('/api/miniapp/products/<int:pid>/enqueue')
def enqueue(pid):
    b=core()
    try:
        qid,new=b.enqueue(pid);b.alog(request.admin_uid,'افزودن محصول به صف',str(pid))
        return jsonify(ok=True,id=qid,created=new)
    except Exception as e:return error(e)


@mini.get('/api/miniapp/queue')
def queue():
    b=core(); page=max(0,int(request.args.get('page',0))); f=request.args.get('filter','pending')
    status={'pending':'in.(pending,processing)','failed':'eq.failed','done':'eq.done','cancelled':'eq.cancelled'}.get(f,'in.(pending,processing)')
    r=b.sb('GET','post_queue',{'select':'*','status':status,'order':'created_at.desc','limit':30,'offset':page*30})
    if not r.ok:return error(r.text,502)
    items=r.json() or []; names=b.product_names([x['product_id'] for x in items])
    for x in items:x['product_name']=names.get(x['product_id'],str(x['product_id']))
    return jsonify(ok=True,items=items,page=page)


@mini.post('/api/miniapp/queue/<int:qid>/action')
def queue_action(qid):
    b=core(); d=request.get_json(force=True); act=d.get('action'); item=b.get_item(qid)
    if not item:return error('مورد صف پیدا نشد',404)
    try:
        if act=='cancel':
            r=b.sb('PATCH','post_queue',{'id':f'eq.{qid}','status':'in.(pending,failed)'},{'status':'cancelled'})
            if not r.ok:return error(r.text,502)
            b.alog(request.admin_uid,'لغو مورد صف',str(qid))
        elif act=='retry':
            if item.get('status')!='failed':return error('فقط مورد ناموفق قابل تلاش مجدد است')
            r=b.sb('PATCH','post_queue',{'id':f'eq.{qid}'},{'status':'pending','last_error':None})
            if not r.ok:return error(r.text,502)
            b.alog(request.admin_uid,'تلاش مجدد صف',str(qid))
        elif act=='publish':
            state,results,msg=b.publish_queue_item(qid)
            return jsonify(ok=bool(state),state=state,results=results,message=msg)
        elif act=='duplicate':
            new,_=b.enqueue(item['product_id'],copy_from=item);b.alog(request.admin_uid,'انتشار دوباره از صف',str(qid))
            return jsonify(ok=True,id=new)
        elif act=='edit':
            patch={k:d[k] for k in ('caption_override','image_override') if k in d}
            if not patch:return error('متنی برای ذخیره ارسال نشده')
            r=b.sb('PATCH','post_queue',{'id':f'eq.{qid}','status':'in.(pending,failed)'},patch)
            if not r.ok:return error(r.text,502)
            b.alog(request.admin_uid,'ویرایش پست صف',str(qid))
        elif act=='schedule':
            when=b.parse_when(str(d.get('when','')))
            if not when:return error('زمان‌بندی نامعتبر است')
            b.set_schedule(qid,when,request.admin_uid)
        elif act=='unschedule':
            b.sb('PATCH','post_queue',{'id':f'eq.{qid}'},{'scheduled_at':None});b.alog(request.admin_uid,'حذف زمان‌بندی',str(qid))
        elif act=='ai':
            p=b.get_product(item['product_id']); variants=b.ai_variants(p,3)
            return jsonify(ok=True,variants=variants)
        else:return error('عملیات ناشناخته')
        return jsonify(ok=True)
    except Exception as e:return error(e)


@mini.get('/api/miniapp/history')
def history():
    b=core(); days=30 if request.args.get('days')=='30' else 7
    since=b.iso(b.utcnow()-timedelta(days=days))
    r=b.sb('GET','post_history',{'select':'created_at,platform,success,product_id,product_name,queue_id,batch,error','created_at':f'gte.{since}','order':'created_at.desc','limit':3000})
    if not r.ok:return error(r.text,502)
    rows=r.json() or []; posts={}; daily={}; top={}
    for h in rows:
        key=h.get('batch') or (f"q{h['queue_id']}" if h.get('queue_id') else f"{h.get('product_id')}@{str(h.get('created_at'))[:16]}")
        day=b.to_local(h['created_at']).date().isoformat()
        p=posts.setdefault(key,{'day':day,'ok':False,'name':h.get('product_name')})
        p['ok']=p['ok'] or bool(h.get('success'))
    for p in posts.values():
        if p['ok']:
            daily[p['day']]=daily.get(p['day'],0)+1
            if p['name']:top[p['name']]=top.get(p['name'],0)+1
    return jsonify(ok=True,items=rows,days=days,posts_total=len(posts),posts_ok=sum(1 for p in posts.values() if p['ok']),posts_failed=sum(1 for p in posts.values() if not p['ok']),daily=daily,top=sorted([{'name':k,'count':v} for k,v in top.items()],key=lambda x:-x['count'])[:5])


@mini.get('/api/miniapp/calendar')
def calendar():
    b=core(); week=max(-4,min(8,int(request.args.get('week',0))))
    start=(datetime.now(b.TZ)+timedelta(days=7*week)).replace(hour=0,minute=0,second=0,microsecond=0); end=start+timedelta(days=7)
    r=b.sb('GET','post_queue',{'select':'id,product_id,status,scheduled_at','and':f'(scheduled_at.gte.{b.iso(start)},scheduled_at.lt.{b.iso(end)})','status':'neq.cancelled','order':'scheduled_at.asc','limit':150})
    items=r.json() if r.ok else []; names=b.product_names([x['product_id'] for x in items])
    for x in items:x['product_name']=names.get(x['product_id'],str(x['product_id']))
    return jsonify(ok=True,items=items,week=week,start=start.isoformat(),post_times=b.post_times())


@mini.get('/api/miniapp/settings')
def settings():
    b=core()
    return jsonify(ok=True,platforms=[{'name':p.name,'enabled':b.plat_enabled(p.name)} for p in b.PLATFORMS],post_times=b.post_times(),queue_gap=b.queue_gap(),ai_best=b.cfg('cfg_ai_best','0')=='1')


@mini.patch('/api/miniapp/settings')
def update_settings():
    b=core(); d=request.get_json(force=True); uid=request.admin_uid
    try:
        if 'platforms' in d:
            for name,val in d['platforms'].items():
                if name not in [p.name for p in b.PLATFORMS]:continue
                b.cfg_set('cfg_en_'+name,'1' if val else '0');b.alog(uid,'تغییر وضعیت مقصد',f'{name}:{val}')
        if 'post_times' in d:
            times=[b.norm_time(x) for x in d['post_times'] if b._valid_time(x)]
            b.save_times(sorted(set(times)),uid)
        if 'queue_gap' in d:
            gap=max(0,min(1440,int(d['queue_gap'])));b.cfg_set('cfg_queue_gap',gap);b.alog(uid,'تغییر فاصله صف',str(gap))
        if 'ai_best' in d:
            b.cfg_set('cfg_ai_best','1' if d['ai_best'] else '0');b.alog(uid,'تغییر انتخاب بهترین متن AI',str(d['ai_best']))
        return jsonify(ok=True)
    except Exception as e:return error(e)


@mini.get('/api/miniapp/log')
def log_items():
    b=core();r=b.sb('GET','admin_log',{'select':'*','order':'created_at.desc','limit':50})
    if not r.ok:return error(r.text,502)
    return jsonify(ok=True,items=r.json() or [])

@mini.post('/api/miniapp/manual/ai')
def manual_ai():
    b=core(); d=request.get_json(force=True); src=(d.get('text') or '').strip()
    if not src:return error('ابتدا متن خام پست را وارد کنید')
    if len(src)>b.CP_MAX_TEXT:return error('متن بیش از حد طولانی است')
    try:
        out=b.cp_ai_rewrite(src)
        if not out:return error('هوش مصنوعی متن معتبر تولید نکرد؛ متن اصلی را نگه دارید و دوباره تلاش کنید')
        return jsonify(ok=True,text=out)
    except Exception as e:return error(e)


@mini.post('/api/miniapp/manual/publish')
def manual_publish():
    b=core(); d=request.get_json(force=True); text=(d.get('text') or '').strip(); image_url=(d.get('image_url') or '').strip()
    targets=set(d.get('targets') or [])
    if not text and not image_url:return error('متن یا تصویر برای انتشار لازم است')
    if len(text)>b.CP_MAX_TEXT:return error('متن بیش از حد طولانی است')
    selected=[p for p in b.PLATFORMS if p.name in targets]
    if not selected:return error('حداقل یک مقصد را انتخاب کنید')
    try: imgs=[b.load_image(image_url)] if image_url else []
    except Exception as e:return error('دریافت تصویر ناموفق بود: '+b.safe(e))
    results={}
    for p in selected:
        try:results[p.name]=bool(b.cp_send(p,imgs,text))
        except Exception as e:results[p.name]=False
    b.alog(request.admin_uid,'پست دستی از مینی‌اپ',' / '.join(f'{k}:{"ok" if v else "fail"}' for k,v in results.items()))
    return jsonify(ok=all(results.values()),results=results)

@mini.get('/api/miniapp/queue/<int:qid>/preview')
def queue_preview(qid):
    b=core(); item=b.get_item(qid)
    if not item:return error('مورد صف پیدا نشد',404)
    p=b.get_product(item['product_id']) or {}
    body=item.get('caption_override') or '(متن هنگام انتشار با هوش مصنوعی تولید می‌شود)'
    plat=b.PLATFORMS[0] if b.PLATFORMS else None
    caption=b.build_caption(p,body,plat) if plat else body
    return jsonify(ok=True,name=p.get('name','محصول'),caption=caption,image=item.get('image_override') or p.get('image_url'))
