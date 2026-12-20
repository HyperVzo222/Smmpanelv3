import os, sqlite3, logging, secrets
from datetime import datetime, timezone
from functools import wraps
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv
from flask import Flask, render_template, request, redirect, url_for, flash, session, g, jsonify
from flask_wtf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.security import generate_password_hash, check_password_hash

load_dotenv()
app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.getenv("SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE","0") == "1",
    MAX_CONTENT_LENGTH=1_000_000,
)
CSRFProtect(app)
limiter = Limiter(get_remote_address, app=app, default_limits=["300 per hour"])
DB_PATH = os.getenv("DATABASE_PATH", "instance/smm_panel.sqlite")
os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
logging.basicConfig(filename="smm_panel.log", level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log=logging.getLogger("smm")

def db():
    if "db" not in g:
        g.db=sqlite3.connect(DB_PATH)
        g.db.row_factory=sqlite3.Row
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db

@app.teardown_appcontext
def close_db(exc):
    con=g.pop("db",None)
    if con: con.close()

def init_db():
    con=sqlite3.connect(DB_PATH)
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript("""
    CREATE TABLE IF NOT EXISTS users(
      id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL,
      password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user',
      balance_cents INTEGER NOT NULL DEFAULT 0 CHECK(balance_cents>=0),
      created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS services(
      id INTEGER PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
      description TEXT NOT NULL DEFAULT '', price_per_1000_cents INTEGER NOT NULL CHECK(price_per_1000_cents>=0),
      min_qty INTEGER NOT NULL DEFAULT 10, max_qty INTEGER NOT NULL DEFAULT 100000,
      provider_service_id TEXT, active INTEGER NOT NULL DEFAULT 1);
    CREATE TABLE IF NOT EXISTS orders(
      id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
      service_id INTEGER NOT NULL REFERENCES services(id), link TEXT NOT NULL,
      quantity INTEGER NOT NULL, charge_cents INTEGER NOT NULL,
      provider_order_id TEXT, status TEXT NOT NULL DEFAULT 'Pending',
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS deposits(
      id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
      amount_cents INTEGER NOT NULL CHECK(amount_cents>0),
      note TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'Pending',
      created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS ledger(
      id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
      amount_cents INTEGER NOT NULL, kind TEXT NOT NULL, reference TEXT NOT NULL,
      created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS app_settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS tickets(
      id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
      subject TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'Open', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS ticket_messages(
      id INTEGER PRIMARY KEY, ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
      sender_id INTEGER NOT NULL REFERENCES users(id), sender_role TEXT NOT NULL,
      message TEXT NOT NULL, created_at TEXT NOT NULL);
    """)
    # Safe additive migrations for existing installations.
    cols={r[1] for r in con.execute("PRAGMA table_info(services)").fetchall()}
    if "provider_rate_usd" not in cols: con.execute("ALTER TABLE services ADD COLUMN provider_rate_usd REAL NOT NULL DEFAULT 0")
    if "price_override" not in cols: con.execute("ALTER TABLE services ADD COLUMN price_override INTEGER NOT NULL DEFAULT 0")
    admin=os.getenv("ADMIN_USERNAME","admin")
    pw=os.getenv("ADMIN_PASSWORD","")
    if pw and not con.execute("SELECT id FROM users WHERE username=?",(admin,)).fetchone():
        con.execute("INSERT INTO users(username,password_hash,role,created_at) VALUES(?,?,?,?)",
                    (admin,generate_password_hash(pw), "admin", now()))
    if not con.execute("SELECT id FROM services LIMIT 1").fetchone():
        con.executemany("""INSERT INTO services(name,category,description,price_per_1000_cents,min_qty,max_qty,provider_service_id)
          VALUES(?,?,?,?,?,?,?)""",[
          ("Instagram takipçi (demo)","Instagram","Demo servis; gerçek sağlayıcı bağlı değil.",150,10,10000,""),
          ("YouTube görüntülenme (demo)","YouTube","Demo servis; gerçek sağlayıcı bağlı değil.",250,100,50000,""),
          ("TikTok beğeni (demo)","TikTok","Demo servis; gerçek sağlayıcı bağlı değil.",120,10,20000,"")])
    con.commit(); con.close()

def now(): return datetime.now(timezone.utc).isoformat(timespec="seconds")
def money(cents): return f"₺{cents/100:.2f}"
app.jinja_env.globals["money"]=money

def current_user():
    uid=session.get("uid")
    return db().execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone() if uid else None
@app.context_processor
def inject_user(): return {"me":current_user()}

def login_required(fn):
    @wraps(fn)
    def wrapper(*a,**kw):
        if not current_user():
            flash("Devam etmek için giriş yapmalısın.","warning"); return redirect(url_for("login"))
        return fn(*a,**kw)
    return wrapper
def admin_required(fn):
    @wraps(fn)
    def wrapper(*a,**kw):
        u=current_user()
        if not u or u["role"]!="admin": return ("Yetkisiz erişim",403)
        return fn(*a,**kw)
    return wrapper

def setting(key, default=""):
    row=db().execute("SELECT value FROM app_settings WHERE key=?",(key,)).fetchone()
    return row["value"] if row else default

def save_setting(key, value):
    db().execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(key,str(value)))
    db().commit()

def pricing_config():
    try: fx=Decimal(setting("usd_try", os.getenv("USD_TRY_RATE","0")))
    except Exception: fx=Decimal("0")
    try: margin=Decimal(setting("profit_margin", "30"))
    except Exception: margin=Decimal("30")
    return fx, margin

def provider_configured():
    return bool((setting("provider_api_url", os.getenv("PROVIDER_API_URL","")) or "").strip() and os.getenv("PROVIDER_API_KEY","" ).strip())

class Provider:
    """Generic SMM Panel API adapter (services/add/status). Provider-specific docs may require adaptation."""
    def __init__(self):
        self.base=(setting("provider_api_url", os.getenv("PROVIDER_API_URL","")) or "").strip()
        self.key=os.getenv("PROVIDER_API_KEY","").strip()
    @property
    def demo(self): return not (self.base and self.key)
    def call(self, data):
        if self.demo: return {"demo":True}
        parsed=urlparse(self.base)
        if parsed.scheme!="https" or not parsed.netloc:
            raise ValueError("Sağlayıcı API adresi HTTPS olmalı.")
        payload={"key":self.key,**data}
        r=requests.post(self.base,data=payload,timeout=20)
        r.raise_for_status()
        result=r.json()
        if isinstance(result,dict) and result.get("error"): raise ValueError(str(result["error"]))
        return result
    def services(self): return self.call({"action":"services"})
    def add(self, service_id, link, quantity):
        return self.call({"action":"add","service":service_id,"link":link,"quantity":quantity})
    def status(self, order_id): return self.call({"action":"status","order":order_id})

@app.route("/")
def index():
    services=db().execute("SELECT * FROM services WHERE active=1 ORDER BY category,name").fetchall()
    return render_template("index.html",services=services,demo=Provider().demo)

@app.route("/register",methods=["GET","POST"])
@limiter.limit("5 per minute", methods=["POST"])
def register():
    if request.method=="POST":
        username=request.form.get("username","").strip()
        password=request.form.get("password","")
        if len(username)<3 or len(username)>32 or not username.replace("_","").isalnum():
            flash("Kullanıcı adı 3-32 karakter olmalı; harf, rakam ve _ kullan.","danger")
        elif len(password)<10:
            flash("Şifre en az 10 karakter olmalı.","danger")
        else:
            try:
                cur=db().execute("INSERT INTO users(username,password_hash,created_at) VALUES(?,?,?)",
                    (username,generate_password_hash(password),now()))
                db().commit(); session.clear(); session["uid"]=cur.lastrowid
                flash("Hesabın oluşturuldu.","success"); return redirect(url_for("dashboard"))
            except sqlite3.IntegrityError: flash("Bu kullanıcı adı kullanımda.","danger")
    return render_template("auth.html",mode="register")

@app.route("/login",methods=["GET","POST"])
@limiter.limit("8 per minute",methods=["POST"])
def login():
    if request.method=="POST":
        u=db().execute("SELECT * FROM users WHERE username=?",(request.form.get("username","").strip(),)).fetchone()
        if u and check_password_hash(u["password_hash"],request.form.get("password","")):
            session.clear(); session["uid"]=u["id"]
            return redirect(url_for("admin") if u["role"]=="admin" else url_for("dashboard"))
        flash("Kullanıcı adı veya şifre hatalı.","danger")
    return render_template("auth.html",mode="login")

@app.post("/logout")
@login_required
def logout():
    session.clear(); flash("Oturum kapatıldı.","success"); return redirect(url_for("index"))

@app.route("/dashboard")
@login_required
def dashboard():
    u=current_user()
    orders=db().execute("""SELECT o.*,s.name service_name FROM orders o JOIN services s ON s.id=o.service_id
      WHERE o.user_id=? ORDER BY o.id DESC LIMIT 10""",(u["id"],)).fetchall()
    deposits=db().execute("SELECT * FROM deposits WHERE user_id=? ORDER BY id DESC LIMIT 5",(u["id"],)).fetchall()
    return render_template("dashboard.html",orders=orders,deposits=deposits)

@app.route("/order",methods=["GET","POST"])
@login_required
def order():
    services=db().execute("SELECT * FROM services WHERE active=1 ORDER BY category,name").fetchall()
    if request.method=="POST":
        try:
            sid=int(request.form.get("service_id","0")); qty=int(request.form.get("quantity","0"))
            link=request.form.get("link","").strip()
            s=db().execute("SELECT * FROM services WHERE id=? AND active=1",(sid,)).fetchone()
            if not s: raise ValueError("Servis bulunamadı.")
            if not (s["min_qty"]<=qty<=s["max_qty"]): raise ValueError("Adet servis limitleri dışında.")
            p=urlparse(link)
            if p.scheme not in ("https","http") or not p.netloc: raise ValueError("Geçerli bir bağlantı gir.")
            charge=(s["price_per_1000_cents"]*qty+999)//1000
            con=db(); con.execute("BEGIN IMMEDIATE")
            u=con.execute("SELECT * FROM users WHERE id=?",(session["uid"],)).fetchone()
            if u["balance_cents"]<charge: raise ValueError("Yetersiz bakiye. Önce bakiye talebi oluştur.")
            # Provider is called before committing the debit; external provider failures don't charge user.
            result={"demo":True}
            live_provider=Provider()
            if not live_provider.demo:
                if not s["provider_service_id"]: raise ValueError("Bu servis için sağlayıcı servis ID'si tanımlanmamış.")
                result=live_provider.add(s["provider_service_id"],link,qty)
            poid=str(result.get("order","")) if isinstance(result,dict) else ""
            status="Demo / sağlayıcı bekleniyor" if Provider().demo else "Pending"
            con.execute("UPDATE users SET balance_cents=balance_cents-? WHERE id=?",(charge,u["id"]))
            cur=con.execute("""INSERT INTO orders(user_id,service_id,link,quantity,charge_cents,provider_order_id,status,created_at,updated_at)
              VALUES(?,?,?,?,?,?,?,?,?)""",(u["id"],sid,link,qty,charge,poid,status,now(),now()))
            con.execute("INSERT INTO ledger(user_id,amount_cents,kind,reference,created_at) VALUES(?,?,?,?,?)",
                        (u["id"],-charge,"order",str(cur.lastrowid),now()))
            con.commit()
            flash(f"Sipariş #{cur.lastrowid} oluşturuldu. Ücret: {money(charge)}","success")
            return redirect(url_for("dashboard"))
        except (ValueError,TypeError,sqlite3.Error,requests.RequestException) as e:
            db().rollback(); log.exception("order_create_failed"); flash(str(e)[:200],"danger")
    return render_template("order.html",services=services)

@app.get("/api/quote")
@login_required
def quote():
    """Live order estimate. Final charge is recalculated server-side on submission."""
    try:
        sid=int(request.args.get("service_id", "0")); qty=int(request.args.get("quantity", "0"))
        service=db().execute("SELECT price_per_1000_cents,min_qty,max_qty FROM services WHERE id=? AND active=1",(sid,)).fetchone()
        if not service: return jsonify(ok=False,error="Servis bulunamadı."),404
        if qty < service["min_qty"] or qty > service["max_qty"]:
            return jsonify(ok=False,error=f"Miktar {service['min_qty']}–{service['max_qty']} arasında olmalı.",min=service["min_qty"],max=service["max_qty"])
        charge=(service["price_per_1000_cents"]*qty+999)//1000
        u=current_user()
        return jsonify(ok=True,charge_cents=charge,charge=money(charge),balance_cents=u["balance_cents"],
                       sufficient=u["balance_cents"]>=charge,remaining_cents=u["balance_cents"]-charge)
    except (TypeError,ValueError): return jsonify(ok=False,error="Geçerli bir miktar gir."),400

@app.route("/support",methods=["GET","POST"])
@login_required
def support():
    u=current_user()
    if request.method=="POST":
        subject=request.form.get("subject","").strip()[:120]
        message=request.form.get("message","").strip()[:3000]
        if len(subject)<4 or len(message)<5:
            flash("Konu ve mesaj en az birkaç karakter olmalı.","danger")
        else:
            cur=db().execute("INSERT INTO tickets(user_id,subject,created_at,updated_at) VALUES(?,?,?,?)",(u["id"],subject,now(),now()))
            db().execute("INSERT INTO ticket_messages(ticket_id,sender_id,sender_role,message,created_at) VALUES(?,?,?,?,?)",(cur.lastrowid,u["id"],u["role"],message,now()))
            db().commit(); flash("Destek talebin oluşturuldu.","success"); return redirect(url_for("support_ticket",ticket_id=cur.lastrowid))
    tickets=db().execute("SELECT * FROM tickets WHERE user_id=? ORDER BY updated_at DESC",(u["id"],)).fetchall()
    return render_template("support.html",tickets=tickets)

@app.route("/support/<int:ticket_id>",methods=["GET","POST"])
@login_required
def support_ticket(ticket_id):
    u=current_user(); t=db().execute("SELECT * FROM tickets WHERE id=? AND user_id=?",(ticket_id,u["id"])).fetchone()
    if not t: return ("Talep bulunamadı",404)
    if request.method=="POST":
        msg=request.form.get("message","").strip()[:3000]
        if not msg: flash("Mesaj boş olamaz.","danger")
        elif t["status"]=="Closed": flash("Bu talep kapatılmış.","warning")
        else:
            db().execute("INSERT INTO ticket_messages(ticket_id,sender_id,sender_role,message,created_at) VALUES(?,?,?,?,?)",(ticket_id,u["id"],u["role"],msg,now()))
            db().execute("UPDATE tickets SET updated_at=? WHERE id=?",(now(),ticket_id)); db().commit(); flash("Mesajın gönderildi.","success")
        return redirect(url_for("support_ticket",ticket_id=ticket_id))
    messages=db().execute("SELECT m.*,u.username FROM ticket_messages m JOIN users u ON u.id=m.sender_id WHERE m.ticket_id=? ORDER BY m.id",(ticket_id,)).fetchall()
    return render_template("ticket_detail.html",ticket=t,messages=messages,admin_view=False)

@app.route("/admin/support/<int:ticket_id>",methods=["GET","POST"])
@login_required
@admin_required
def admin_ticket(ticket_id):
    t=db().execute("SELECT t.*,u.username FROM tickets t JOIN users u ON u.id=t.user_id WHERE t.id=?",(ticket_id,)).fetchone()
    if not t: return ("Talep bulunamadı",404)
    if request.method=="POST":
        action=request.form.get("action","reply")
        if action in ("close","reopen"):
            db().execute("UPDATE tickets SET status=?,updated_at=? WHERE id=?",("Closed" if action=="close" else "Open",now(),ticket_id)); db().commit()
            flash("Destek talebi güncellendi.","success")
        else:
            msg=request.form.get("message","").strip()[:3000]
            if msg:
                db().execute("INSERT INTO ticket_messages(ticket_id,sender_id,sender_role,message,created_at) VALUES(?,?,?,?,?)",(ticket_id,session["uid"],"admin",msg,now()))
                db().execute("UPDATE tickets SET status='Answered',updated_at=? WHERE id=?",(now(),ticket_id)); db().commit(); flash("Yanıt gönderildi.","success")
        return redirect(url_for("admin_ticket",ticket_id=ticket_id))
    messages=db().execute("SELECT m.*,u.username FROM ticket_messages m JOIN users u ON u.id=m.sender_id WHERE m.ticket_id=? ORDER BY m.id",(ticket_id,)).fetchall()
    return render_template("ticket_detail.html",ticket=t,messages=messages,admin_view=True)

@app.post("/admin/settings")
@login_required
@admin_required
def admin_settings():
    try:
        fx=Decimal(request.form.get("usd_try","0").replace(",",".")); margin=Decimal(request.form.get("profit_margin","30").replace(",","."))
        endpoint=request.form.get("provider_api_url","").strip()
        if fx<=0 or fx>1000 or margin<0 or margin>500: raise ValueError()
        if endpoint and (urlparse(endpoint).scheme!="https" or not urlparse(endpoint).netloc): raise ValueError()
        save_setting("usd_try",str(fx)); save_setting("profit_margin",str(margin)); save_setting("provider_api_url",endpoint)
        flash("Fiyatlandırma ve API adresi ayarları kaydedildi. API anahtarını Render Environment bölümünde PROVIDER_API_KEY olarak tanımla.","success")
    except Exception:
        db().rollback(); flash("Kur, kâr marjı veya HTTPS API adresini kontrol et.","danger")
    return redirect(url_for("admin"))

@app.post("/admin/api-test")
@login_required
@admin_required
def admin_api_test():
    try:
        p=Provider()
        if p.demo: raise ValueError("API adresi veya sunucu ortamındaki API anahtarı eksik.")
        data=p.services()
        if not isinstance(data,list): raise ValueError("Servis API yanıtı beklenen liste biçiminde değil.")
        save_setting("api_last_status","active"); save_setting("api_last_check",now())
        flash(f"API bağlantısı başarılı. {len(data)} servis bulundu.","success")
    except Exception as e:
        save_setting("api_last_status","error"); save_setting("api_last_check",now())
        log.exception("provider_api_test_failed"); flash("API bağlantı testi başarısız: "+str(e)[:180],"danger")
    return redirect(url_for("admin"))

@app.route("/deposit",methods=["GET","POST"])
@login_required
def deposit():
    if request.method=="POST":
        try:
            amount=Decimal(request.form.get("amount","0").replace(",","."))
            cents=int(amount*100)
            if amount!=amount.quantize(Decimal("0.01")) or cents<100 or cents>10000000: raise ValueError()
            cur=db().execute("INSERT INTO deposits(user_id,amount_cents,note,created_at) VALUES(?,?,?,?)",
                (session["uid"],cents,request.form.get("note","")[:250],now()))
            db().commit(); flash("Bakiye talebin yönetici onayına gönderildi.","success"); return redirect(url_for("dashboard"))
        except (InvalidOperation,ValueError): flash("Tutar ₺1 ile ₺100.000 arasında olmalı.","danger")
    return render_template("deposit.html")

@app.route("/admin")
@login_required
@admin_required
def admin():
    con=db()
    users=con.execute("SELECT id,username,role,balance_cents,created_at FROM users ORDER BY id DESC LIMIT 100").fetchall()
    deposits=con.execute("SELECT d.*,u.username FROM deposits d JOIN users u ON u.id=d.user_id ORDER BY d.id DESC LIMIT 100").fetchall()
    orders=con.execute("SELECT o.*,u.username,s.name service_name FROM orders o JOIN users u ON u.id=o.user_id JOIN services s ON s.id=o.service_id ORDER BY o.id DESC LIMIT 100").fetchall()
    services=con.execute("SELECT * FROM services ORDER BY id").fetchall()
    tickets=con.execute("SELECT t.*,u.username,(SELECT message FROM ticket_messages m WHERE m.ticket_id=t.id ORDER BY m.id DESC LIMIT 1) last_message FROM tickets t JOIN users u ON u.id=t.user_id ORDER BY CASE WHEN t.status='Open' THEN 0 ELSE 1 END,t.updated_at DESC LIMIT 100").fetchall()
    stats={"users":con.execute("SELECT COUNT(*) FROM users WHERE role='user'").fetchone()[0],"orders":con.execute("SELECT COUNT(*) FROM orders").fetchone()[0],"revenue":con.execute("SELECT COALESCE(SUM(charge_cents),0) FROM orders").fetchone()[0],"pending":con.execute("SELECT COUNT(*) FROM deposits WHERE status='Pending'").fetchone()[0],"services":con.execute("SELECT COUNT(*) FROM services WHERE active=1").fetchone()[0],"balance":con.execute("SELECT COALESCE(SUM(balance_cents),0) FROM users").fetchone()[0]}
    daily=con.execute("SELECT substr(created_at,1,10) day,COUNT(*) total,COALESCE(SUM(charge_cents),0) revenue FROM orders WHERE created_at >= date('now','-6 day') GROUP BY substr(created_at,1,10) ORDER BY day").fetchall()
    fx,margin=pricing_config()
    return render_template("admin.html",users=users,deposits=deposits,orders=orders,services=services,demo=Provider().demo,stats=stats,daily=daily,tickets=tickets,fx=fx,margin=margin,api_status=setting("api_last_status","not_checked"),api_last_check=setting("api_last_check",""),api_key_set=bool(os.getenv("PROVIDER_API_KEY","")),config_provider_url=setting("provider_api_url",os.getenv("PROVIDER_API_URL","")))

@app.post("/admin/deposit/<int:did>/approve")
@login_required
@admin_required
def approve_deposit(did):
    con=db(); con.execute("BEGIN IMMEDIATE")
    d=con.execute("SELECT * FROM deposits WHERE id=?",(did,)).fetchone()
    if d and d["status"]=="Pending":
        con.execute("UPDATE deposits SET status='Approved' WHERE id=?",(did,))
        con.execute("UPDATE users SET balance_cents=balance_cents+? WHERE id=?",(d["amount_cents"],d["user_id"]))
        con.execute("INSERT INTO ledger(user_id,amount_cents,kind,reference,created_at) VALUES(?,?,?,?,?)",
                    (d["user_id"],d["amount_cents"],"deposit",str(did),now()))
        con.commit(); flash("Bakiye talebi onaylandı.","success")
    else: con.rollback(); flash("Talep bulunamadı veya daha önce işlenmiş.","warning")
    return redirect(url_for("admin"))

@app.post("/admin/deposit/<int:did>/reject")
@login_required
@admin_required
def reject_deposit(did):
    con=db(); con.execute("UPDATE deposits SET status='Rejected' WHERE id=? AND status='Pending'",(did,)); con.commit()
    flash("Talep reddedildi.","info"); return redirect(url_for("admin"))

@app.post("/admin/service")
@login_required
@admin_required
def add_service():
    try:
        name=request.form["name"].strip()[:100]; category=request.form["category"].strip()[:60]
        price=int(Decimal(request.form["price"].replace(",","."))*100)
        mn=int(request.form.get("min_qty","10")); mx=int(request.form.get("max_qty","100000"))
        if not name or not category or price<0 or mn<1 or mx<mn: raise ValueError()
        db().execute("""INSERT INTO services(name,category,description,price_per_1000_cents,min_qty,max_qty,provider_service_id,price_override)
          VALUES(?,?,?,?,?,?,?,1)""",(name,category,request.form.get("description","")[:500],price,mn,mx,request.form.get("provider_service_id","")[:80]))
        db().commit(); flash("Servis eklendi.","success")
    except Exception: db().rollback(); flash("Servis bilgilerini kontrol et.","danger")
    return redirect(url_for("admin"))

@app.post("/admin/service/<int:sid>/toggle")
@login_required
@admin_required
def toggle_service(sid):
    db().execute("UPDATE services SET active=1-active WHERE id=?",(sid,)); db().commit()
    return redirect(url_for("admin"))


def parse_provider_decimal(value):
    """Parse provider prices such as 0.05, '0,05', '$0.05' or '0.05 USD'."""
    if value is None:
        raise ValueError("fiyat alanı boş")
    if isinstance(value, bool):
        raise ValueError("fiyat alanı geçersiz")
    raw = str(value).strip()
    if not raw:
        raise ValueError("fiyat alanı boş")
    # Remove common currency labels/symbols and whitespace.
    cleaned = raw.upper().replace("USD", "").replace("TRY", "").replace("TL", "")
    for symbol in ("$", "€", "₺"):
        cleaned = cleaned.replace(symbol, "")
    cleaned = cleaned.replace(" ", "")
    # Handle decimal separators and common thousands separators.
    if "," in cleaned and "." in cleaned:
        # Whichever separator appears last is treated as the decimal separator.
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        number = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        raise ValueError(f"fiyat sayısal değil: {raw[:40]}")
    if not number.is_finite():
        raise ValueError("fiyat sonlu bir sayı değil")
    return number


@app.post("/admin/sync-services")
@login_required
@admin_required
def sync_services():
    p=Provider(); fx,margin=pricing_config()
    if p.demo: flash("API adresi veya API anahtarı eksik. Önce API ayarlarını tamamla.","warning")
    elif fx<=0: flash("Önce yönetim panelinden güncel USD/TRY kurunu gir.","warning")
    else:
        try:
            result=p.services()
            # Some providers wrap the array in a "services" property.
            if isinstance(result, dict) and isinstance(result.get("services"), list):
                result = result["services"]
            if not isinstance(result,list):
                raise ValueError("Sağlayıcı servis listesi beklenen formatta değil.")
            added=updated=skipped=0
            for x in result:
                if not isinstance(x, dict):
                    skipped += 1
                    continue
                pid=str(x.get("service",x.get("id",""))).strip()[:80]
                if not pid:
                    skipped += 1
                    continue
                name=str(x.get("name") or "Servis")[:100]
                category=str(x.get("category") or "Diğer")[:60]
                try:
                    # Providers commonly return the unit rate in "rate".
                    # A few APIs use "price" instead.
                    raw_rate = x.get("rate", x.get("price"))
                    rate = parse_provider_decimal(raw_rate)
                    if rate < 0:
                        skipped += 1
                        continue
                    raw_min = x.get("min", 1)
                    raw_max = x.get("max", 100000)
                    mn=max(1,int(str(raw_min).strip()))
                    mx=max(mn,int(str(raw_max).strip()))
                except (ValueError, TypeError, InvalidOperation):
                    skipped += 1
                    log.warning("provider_service_skipped id=%s rate=%r", pid, x.get("rate", x.get("price")))
                    continue

                sell_try=rate*fx*(Decimal("1")+margin/Decimal("100"))
                price_cents=int((sell_try*100).quantize(Decimal("1")))
                existing=db().execute("SELECT id,price_override FROM services WHERE provider_service_id=?",(pid,)).fetchone()
                if existing:
                    if existing["price_override"]:
                        db().execute("UPDATE services SET name=?,category=?,provider_rate_usd=?,min_qty=?,max_qty=?,active=1 WHERE id=?",(name,category,float(rate),mn,mx,existing["id"]))
                    else:
                        db().execute("UPDATE services SET name=?,category=?,provider_rate_usd=?,price_per_1000_cents=?,min_qty=?,max_qty=?,active=1 WHERE id=?",(name,category,float(rate),price_cents,mn,mx,existing["id"]))
                    updated+=1
                else:
                    db().execute("INSERT INTO services(name,category,description,price_per_1000_cents,min_qty,max_qty,provider_service_id,provider_rate_usd,price_override) VALUES(?,?,?,?,?,?,?,?,0)",(name,category,"API kataloğundan aktarıldı",price_cents,mn,mx,pid,float(rate)))
                    added+=1
            db().commit()
            save_setting("api_last_status","active")
            save_setting("api_last_check",now())
            flash(f"Katalog senkronize edildi: {added} yeni, {updated} güncellenen, {skipped} atlanan servis. USD kuru ve %{margin} kâr marjı uygulandı.","success")
        except Exception as e:
            db().rollback()
            log.exception("service_sync_failed")
            save_setting("api_last_status","error")
            flash("Senkronizasyon başarısız: "+str(e)[:150],"danger")
    return redirect(url_for("admin"))

@app.post("/admin/sync-orders")
@login_required
@admin_required
def sync_orders():
    if Provider().demo: flash("Demo modunda sağlayıcı sipariş durumu sorgulanamaz.","warning")
    else:
        rows=db().execute("SELECT id,provider_order_id FROM orders WHERE provider_order_id IS NOT NULL AND provider_order_id!='' AND status NOT IN ('Completed','Canceled','Partial') LIMIT 100").fetchall()
        updated=0
        for o in rows:
            try:
                result=Provider().status(o["provider_order_id"])
                status=str(result.get("status","Pending"))[:40]
                db().execute("UPDATE orders SET status=?,updated_at=? WHERE id=?",(status,now(),o["id"])); updated+=1
            except Exception: log.exception("order_status_sync_failed id=%s",o["id"])
        db().commit(); flash(f"{updated} sipariş durumu güncellendi.","success")
    return redirect(url_for("admin"))

@app.errorhandler(429)
def ratelimit(e): return render_template("error.html",message="Çok fazla deneme. Biraz sonra tekrar dene."),429
@app.errorhandler(500)
def server_error(e):
    log.exception("server_error"); return render_template("error.html",message="Beklenmeyen bir hata oluştu."),500

init_db()

if __name__=="__main__":
    app.run(host="127.0.0.1",port=5000,debug=False)
