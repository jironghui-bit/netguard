#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""netguard 面板（ngpanel）——v0.2

  /             默认页（孩子自操作）：大字状态 + 「开始上网」+ 右上角「管理」
  /admin        管理端（要密码，默认 1234）：设备管理 + 全局时长 + 特殊时段(网课) + 改密码
  /api/me       默认页取自己的状态（按请求来源 IP 认设备）
  /api/start    默认页「开始上网」：按剩余额度放行并开始倒计时
  /api/stop     默认页「现在结束」：把没用完的时间退回去，并断网
  其余 /api/*   管理端接口，全部要登录态（cookie），未登录返回 401

数据存 devices.json：
  {"admin":{"salt":"..","hash":"..","default":true},
   "schedule":{"enforce":true,"weekday_min":10,"weekend_min":20,"holidays":["2026-10-01"],
               "special":[{"id":"sp1","name":"iPad 上网课","ip":"192.168.2.101",
                           "days":[7],"start":"20:00","end":"21:00","quota_min":60,"enabled":true}]},
   "devices":[{"ip":"192.168.2.101","name":"iPad","until":0,"used_min":0,
               "day":"2026-12-14","grant":0,"sp_used":{}}]}

口径：
  * 时长限制是**全局**的——平时/节假日各一个分钟数，所有受管设备每天同样额度；
  * 「特殊时段」（如周日 20:00–21:00 上网课）按设备单独配置，命中该时段时用它的额度，
    不占全局额度；
  * 新登记的设备默认断网，等孩子在自己设备上打开默认页点「开始上网」。
"""
import hashlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
CONF = os.environ.get("NG_DEVICES", os.path.join(HERE, "devices.json"))
PORT = int(os.environ.get("NG_PORT", "8080"))
HIST = os.environ.get("NG_HISTORY") or os.path.join(os.path.dirname(CONF), "history.jsonl")
SAMPLE_SEC = int(os.environ.get("NG_SAMPLE_SEC", "60"))
COUNTERS = {}                       # ip -> [上次 in 字节, 上次 out 字节]
LAST_SAMPLE = {"t": 0.0}
NGCTL = os.path.join(HERE, "ngctl.py")
LOCK = threading.Lock()
STARTED = time.time()

VERSION = "0.3"
DEFAULT_PW = "1234"
SESS = {}          # token -> 过期时间戳
SESS_TTL = 12 * 3600
FAILS = {}         # 客户端 IP -> [失败次数, 解锁时间]
WD = ["", "周一", "周二", "周三", "周四", "周五", "周六", "周日"]


# ----------------------------------------------------------------- 数据
def _hash(pw, salt):
    return hashlib.sha256((salt + ":" + str(pw)).encode("utf-8")).hexdigest()


def load():
    d = {}
    try:
        with open(CONF, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = {}
    d.setdefault("devices", [])
    s = d.setdefault("schedule", {})
    s.setdefault("enforce", True)
    s.setdefault("weekday_min", 10)
    s.setdefault("weekend_min", 20)
    s.setdefault("holidays", [])
    s.setdefault("special", [])
    s.setdefault("night_block", True)   # 每天 night_hour:00 全部断网
    s.setdefault("night_hour", 1)
    a = d.setdefault("admin", {})
    if "hash" not in a:
        a["salt"] = secrets.token_hex(8)
        a["hash"] = _hash(DEFAULT_PW, a["salt"])
        a["default"] = True
    return d


def save(d):
    tmp = CONF + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CONF)


def ngctl(*args):
    try:
        p = subprocess.run([sys.executable, NGCTL] + list(args),
                           capture_output=True, text=True, timeout=20)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except Exception as e:
        return 1, "", str(e)


def blocked_map():
    rc, out, _ = ngctl("status")
    try:
        return json.loads(out) if out.startswith("{") else {}
    except Exception:
        return {}


def stats_map():
    rc, out, _ = ngctl("stats")
    try:
        return json.loads(out) if out.startswith("{") else {}
    except Exception:
        return {}


def neigh():
    out = {}
    try:
        p = subprocess.run(["ip", "-4", "neigh"], capture_output=True, text=True)
    except Exception:
        return out
    for line in p.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3] == "lladdr":
            out[parts[0]] = parts[4]
    return out


def today(ts=None):
    return time.strftime("%Y-%m-%d", time.localtime(ts or time.time()))


# ----------------------------------------------------------------- 额度口径
def quota_for_day(d, now=None):
    """当天（全局）额度：(分钟, 标签)。周六日或 holidays 列表里的日期用节假日额度。"""
    s = d["schedule"]
    t = time.localtime(now or time.time())
    if t.tm_wday >= 5 or time.strftime("%Y-%m-%d", t) in (s.get("holidays") or []):
        return int(s.get("weekend_min", 20)), "节假日"
    return int(s.get("weekday_min", 10)), "平时"


def active_special(d, ip, now=None):
    """当前时刻命中哪条特殊时段（网课等）。命中则不受全局额度约束。"""
    t = time.localtime(now or time.time())
    wd = t.tm_wday + 1          # 1=周一 … 7=周日
    hm = time.strftime("%H:%M", t)
    for r in d["schedule"].get("special") or []:
        if not r.get("enabled", True):
            continue
        if r.get("ip") not in (ip, "*", ""):
            continue
        if wd not in (r.get("days") or []):
            continue
        if str(r.get("start", "")) <= hm < str(r.get("end", "")):
            return r
    return None


def dev_state(d, dev, now=None):
    """一台设备当下的额度/已用/剩余。"""
    now = now or time.time()
    if dev.get("day") != today(now):
        dev["used_min"] = 0
        dev["day"] = today(now)
        dev["until"] = 0
        dev["grant"] = 0
    sp = active_special(d, dev.get("ip", ""), now)
    if sp:
        key = "%s:%s" % (sp.get("id", "sp"), today(now))
        used = int((dev.get("sp_used") or {}).get(key, 0))
        return {"quota_min": int(sp.get("quota_min", 60)), "used_min": used,
                "remain_min": max(0, int(sp.get("quota_min", 60)) - used),
                "kind": "special", "label": sp.get("name", "特殊时段")}
    q, label = quota_for_day(d, now)
    if not d["schedule"].get("enforce", True):
        return {"quota_min": 0, "used_min": 0, "remain_min": 9999,
                "kind": "off", "label": "未启用时长限制"}
    used = int(dev.get("used_min", 0))
    return {"quota_min": q, "used_min": used, "remain_min": max(0, q - used),
            "kind": "global", "label": label}


def sample_history(d, now=None):
    """每分钟把每台设备的流量增量（字节/分钟）追加到 history.jsonl，超过 48 小时的清掉。"""
    now = now or time.time()
    if now - LAST_SAMPLE["t"] < SAMPLE_SEC - 3:
        return
    st = stats_map()
    v = {}
    for dev in d["devices"]:
        ip = dev.get("ip", "")
        if not ip:
            continue
        cur = st.get(ip) or {}
        cin, cout = int(cur.get("in", 0)), int(cur.get("out", 0))
        prev = COUNTERS.get(ip)
        if prev is None or cin < prev[0] or cout < prev[1]:
            din = dout = 0          # 计数器被重建（重启/重装）时当作 0
        else:
            din, dout = cin - prev[0], cout - prev[1]
        COUNTERS[ip] = [cin, cout]
        v[ip] = [din, dout]
    LAST_SAMPLE["t"] = now
    if not v:
        return
    try:
        with open(HIST, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": int(now), "v": v}) + "\n")
    except Exception:
        return
    # 清理 48 小时以前的记录（每次采样顺手做，文件只有几千行）
    cut = now - 48 * 3600
    try:
        keep = []
        dropped = 0
        with open(HIST, encoding="utf-8") as f:
            for line in f:
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                if o.get("t", 0) >= cut:
                    keep.append(line.rstrip("\n"))
                else:
                    dropped += 1
        if dropped:
            tmp = HIST + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(keep) + ("\n" if keep else ""))
            os.replace(tmp, HIST)
    except FileNotFoundError:
        pass
    except Exception:
        pass


def device_view():
    d = load()
    bl = blocked_map()
    st = stats_map()
    nb = neigh()
    rows = []
    for dev in d["devices"]:
        ip = dev.get("ip", "")
        if not ip:
            continue
        stt = dev_state(d, dev)
        left = max(0, int(dev.get("until", 0) - time.time()))
        rows.append({
            "ip": ip, "name": dev.get("name", ip),
            "blocked": ip in bl,
            "drop_packets": (bl.get(ip) or {}).get("packets", 0),
            "rx": (st.get(ip) or {}).get("in", 0),
            "tx": (st.get(ip) or {}).get("out", 0),
            "quota_min": stt["quota_min"],
            "used_min": stt["used_min"],
            "remain_min": stt["remain_min"],
            "kind": stt["kind"],
            "label": stt["label"],
            "left_sec": left,
            "online": ip in nb,
            "mac": nb.get(ip, ""),
        })
    rows.sort(key=lambda r: [int(x) if x.isdigit() else 0 for x in r["ip"].split(".")])
    return rows


def find_dev(d, ip):
    for dev in d["devices"]:
        if dev.get("ip") == ip:
            return dev
    return None


# ----------------------------------------------------------------- 样式 / 页面
CSS = """
*{box-sizing:border-box}body{margin:0;background:#0f1115;color:#e7ecf3;
font:15px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;padding:16px}
a{color:#3fd0c9}
.wrap{max-width:760px;margin:0 auto}h1{font-size:19px;margin:0 0 4px}
.sub{color:#8b98a9;font-size:12.5px;margin-bottom:14px}
.card{background:#171b22;border:1px solid #232a34;border-radius:14px;padding:14px;margin-bottom:12px}
.ttl{font-weight:700;font-size:15px;margin-bottom:8px}
.row{display:flex;align-items:center;gap:8px;padding:9px 0;border-bottom:1px solid #20262f;flex-wrap:wrap}
.row:last-child{border-bottom:0}
.nm{flex:1;min-width:170px}.nm b{font-size:14.5px}
.ip{color:#8b98a9;font-size:12px;font-family:ui-monospace,monospace;line-height:1.5}
.btn{border:0;border-radius:9px;padding:8px 12px;font-size:13px;font-weight:600;cursor:pointer;
color:#04222a;background:#3fd0c9;white-space:nowrap}
.btn.red{background:#ff6b6b;color:#2a0808}.btn.gray{background:#2a3340;color:#c8d2de}
.tag{font-size:11px;padding:1px 7px;border-radius:8px;border:1px solid #2b3441;color:#8b98a9}
.tag.bad{color:#ff8a8a;border-color:#5c2a2a;background:#2a1414}
.tag.ok{color:#63e6b0;border-color:#1e4a3a;background:#10241c}
.warn{background:#2a2113;border-color:#5c4a20;color:#ffcf8a;font-size:13px}
.adm{position:fixed;top:14px;right:16px;font-size:13px;color:#8b98a9;border:1px solid #2b3441;
border-radius:999px;padding:5px 12px;background:#171b22;text-decoration:none}
.form{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.form input,.form select{padding:9px 10px;border-radius:9px;border:1px solid #2b3441;
background:#0e1319;color:#e7ecf3;font-size:13px;min-width:0}
.form input[type=number]{width:84px}.form input[type=time]{width:110px}
.grid{display:flex;gap:10px;flex-wrap:wrap;align-items:center;font-size:13px}
.grid label{display:flex;gap:6px;align-items:center;color:#c2ccd8}
.days{display:flex;gap:4px;flex-wrap:wrap}
.days label{font-size:12px;border:1px solid #2b3441;border-radius:8px;padding:4px 6px;color:#c2ccd8}
.kid{max-width:520px;margin:8vh auto;text-align:center}
.kid .big{font-size:30px;font-weight:800;line-height:1.35;margin:10px 0 18px}
.kid .cd{font-size:44px;font-weight:800;font-variant-numeric:tabular-nums;color:#3fd0c9;margin:6px 0 18px}
.kid button{width:100%;padding:20px;border-radius:16px;border:0;font-size:20px;font-weight:800;
background:#3fd0c9;color:#04222a}
.mut{color:#6b7889;font-size:12px}
.ops{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px}
.gop{float:right;display:flex;gap:6px}
.rng{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px}
.rng .btn{padding:5px 10px;font-size:12px}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:#c2ccd8;margin-bottom:6px}
.lg{display:inline-flex;align-items:center;gap:6px}
.lg i{width:10px;height:10px;border-radius:3px;display:inline-block}
canvas{width:100%;height:230px;display:block;touch-action:none}
@media(max-width:520px){
 .ops .btn{padding:6px 10px;font-size:12px}
 .gop{float:none;display:flex;gap:6px;margin-top:8px}
 .rng .btn{padding:4px 8px;font-size:11.5px}
}
.login{max-width:380px;margin:14vh auto;text-align:center}
.login input{width:100%;padding:14px;border-radius:12px;border:1px solid #2b3441;background:#0e1319;
color:#e7ecf3;font-size:16px;margin:10px 0}
.login button{width:100%;padding:14px;border-radius:12px;border:0;font-size:16px;font-weight:700;
background:#3fd0c9;color:#04222a}
"""

LOGIN = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>netguard 登录</title>
<style>__CSS__</style></head><body><div class="login">
<div style="font-size:22px;font-weight:800;margin-bottom:6px">netguard 管理端</div>
<div class="mut" style="margin-bottom:14px">请输入管理密码（默认 1234，建议登录后修改）</div>
<input id="pw" type="password" placeholder="管理密码" autocomplete="current-password"
 onkeydown="if(event.key==='Enter')login()">
<button onclick="login()">登录</button>
<div id="err" class="mut" style="color:#ff8a8a;margin-top:10px"></div>
<div class="mut" style="margin-top:18px"><a href="/">← 返回默认页</a></div>
</div><script>
function login(){
 fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({password:document.getElementById('pw').value})})
 .then(function(r){return r.json()}).then(function(d){
   if(d.ok){location.href='/admin'}else{document.getElementById('err').textContent=d.error||'密码不对'}
 });
}
</script></body></html>"""

ADMIN = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>netguard 管理端</title>
<style>__CSS__</style></head><body><div class="wrap">
<h1>netguard 管理端</h1>
<div class="sub">v__VER__ · 入口 __IFACE__ · 已运行 __UP__ · 受管 <b id="dn">__N__</b> 台 ·
<a href="/">默认页</a> · <a href="#" onclick="logout();return false">退出登录</a></div>

<div class="card warn" id="pwwarn" style="display:none">
  还在用默认密码 1234 —— 建议马上在页面最下方「修改密码」里改掉。</div>

<div class="card">
  <div class="ttl">受管设备 <span class="mut" id="qnote"></span>
    <span class="gop">
      <button class="btn" onclick="gop('allow')">全局开网</button>
      <button class="btn red" onclick="gop('block')">全局断网</button>
    </span></div>
  <div id="list">加载中…</div>
  <div class="mut" style="margin-top:6px">
    <b>开</b> = 放行不限时 · <b>关</b> = 断网 · <b>10/20/30/60</b> = 放行并倒计时这么多分钟</div>
  <div class="form" style="margin-top:10px">
    <input id="nip" placeholder="192.168.2.101" inputmode="decimal">
    <input id="nnm" placeholder="设备名，如 iPad">
    <button class="btn" onclick="addDev()">登记设备</button>
  </div>
  <div class="mut" style="margin-top:6px">
    登记后这台设备默认断网；孩子在设备上打开 <b>http://本机地址/</b> 点「开始上网」才放行。
    设备的网关/DNS 需指向本机（见手册）。</div>
</div>

<div class="card">
  <div class="ttl">全局时长限制</div>
  <div class="mut" style="margin-bottom:10px">
    对所有受管设备生效：每台设备每天可用这么多分钟，到点自动断网。
    「特殊时段」（如网课）在下一节单独配，命中时不占这里的额度。</div>
  <div class="grid">
    <label><input type="checkbox" id="sEn"> 启用时长限制</label>
    <label>平时（周一–周五）<input id="sWd" type="number" min="0" max="1440"> 分钟</label>
    <label>节假日（周六日）<input id="sWe" type="number" min="0" max="1440"> 分钟</label>
    <label>额外节假日日期<input id="sHd" placeholder="2026-10-01,2026-10-02" style="width:190px"></label>
  </div>
  <div class="grid" style="margin-top:8px">
    <label><input type="checkbox" id="nEn"> 每天 <input id="nHr" type="number" min="0" max="23" style="width:60px">:00 全部断网</label>
    <button class="btn" onclick="saveSch()">保存</button>
  </div>
</div>

<div class="card">
  <div class="ttl">特殊时段（网课等，不受全局限制）</div>
  <div id="splist"></div>
  <div class="form" style="margin-top:10px">
    <input id="spName" placeholder="名称，如 iPad 上网课">
    <select id="spIp"></select>
    <div class="days" id="spDays"></div>
    <input id="spStart" type="time" value="20:00">
    <input id="spEnd" type="time" value="21:00">
    <span style="white-space:nowrap"><input id="spQ" type="number" min="1" max="1440" value="60"> 分钟</span>
    <button class="btn" onclick="addSp()">添加</button>
  </div>
  <div class="mut" style="margin-top:6px">例：周日 20:00–21:00，iPad 上网课，60 分钟。</div>
</div>

<div class="card">
  <div class="ttl">修改密码</div>
  <div class="form">
    <input id="pwOld" type="password" placeholder="当前密码" autocomplete="current-password">
    <input id="pwNew" type="password" placeholder="新密码（至少 4 位）" autocomplete="new-password">
    <button class="btn" onclick="chpw()">修改</button>
  </div>
  <div class="mut" id="pwmsg" style="margin-top:6px">默认密码 1234 写在手册上，装完请改掉。</div>
</div>

<div class="card">
  <div class="ttl">流量曲线 <span class="mut">每分钟采样 · 保留 48 小时</span></div>
  <div class="rng" id="rng"></div>
  <div class="legend" id="legend"></div>
  <canvas id="cv"></canvas>
  <div class="mut">滚轮 / 双指缩放 · 拖动平移 · 双击回到最近 4 小时</div>
</div>

<div class="mut" style="margin:14px 0">IPv6：__V6__</div>
</div>
<script>
var S=null, ED=null;
var WD=['','周一','周二','周三','周四','周五','周六','周日'];
var COLORS=['#3fd0c9','#ffb454','#8d7bff','#63e6b0','#ff6b6b','#5aa9ff','#e879f9','#facc15'];
var CH={series:{},now:0,span:4*3600,end:0};

function esc(s){return (s+'').replace(/[<>&"']/g,function(c){
  return {'<':'&lt;','>':'&gt;','&':'&amp;','"':'&quot;',"'":'&#39;'}[c]})}
function fmt(n){return n>=1048576?(n/1048576).toFixed(1)+'MB':n>=1024?(n/1024).toFixed(1)+'KB':n+'B'}
function fmtRate(v){return v>=1048576?(v/1048576).toFixed(2)+' MB/分':v>=1024?(v/1024).toFixed(0)+' KB/分':v+' B/分'}
function left(s){if(s<=0)return'';var m=Math.floor(s/60),x=s%60;return '剩 '+m+':'+(x<10?'0':'')+x}
function api(p,b){
  return fetch(p,{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(b||{})}).then(function(r){return r.json()})}
function getJSON(p){
  return fetch(p).then(function(r){
    if(r.status===401){location.href='/admin';return {ok:false}}
    return r.json()})}

/* ---------------- 设备列表 ---------------- */
function rowHtml(x){
  if(ED===x.ip){
    return '<div class="row"><div class="ops" style="flex:1"><div class="form">'+
      '<input id="eN" value="'+esc(x.name)+'" placeholder="设备名">'+
      '<input id="eI" value="'+x.ip+'" placeholder="IP" inputmode="decimal">'+
      '<button class="btn" onclick="saveDev(\''+x.ip+'\')">保存</button>'+
      '<button class="btn gray" onclick="ED=null;load()">取消</button></div></div></div>';
  }
  var b='<button class="btn" onclick="grant(\''+x.ip+'\',0)">开</button>'+
        '<button class="btn red" onclick="op(\'block\',\''+x.ip+'\')">关</button>';
  [10,20,30,60].forEach(function(m){
    b+='<button class="btn gray" onclick="grant(\''+x.ip+'\','+m+')">'+m+'</button>'});
  b+='<button class="btn gray" onclick="ED=\''+x.ip+'\';load()">改</button>'+
     '<button class="btn gray" onclick="delDev(\''+x.ip+'\')">删</button>';
  return '<div class="row"><div class="nm"><b>'+esc(x.name)+'</b> '+
    (x.blocked?'<span class="tag bad">断网中</span>':'<span class="tag ok">可用</span>')+
    (x.kind==='special'?' <span class="tag ok">'+esc(x.label)+'</span>':'')+
    (x.left_sec>0?' <span class="tag ok">'+left(x.left_sec)+'</span>':'')+
    '<div class="ip">'+x.ip+' · 今日 '+x.used_min+'/'+x.quota_min+' 分钟 · ↓'+fmt(x.rx)+' ↑'+fmt(x.tx)+
    (x.online?' · 在线':' · 离线')+(x.blocked&&x.drop_packets?' · 已拦'+x.drop_packets+'包':'')+
    '</div></div><div class="ops">'+b+'</div></div>';
}

function spRow(r,i){
  var days=(r.days||[]).map(function(d){return WD[d]}).join('、');
  return '<div class="row"><div class="nm"><b>'+esc(r.name)+'</b>'+
    (r.enabled?'':' <span class="tag">已停用</span>')+
    '<div class="ip">'+(r.ip==='*'?'全部设备':esc(r.ip))+' · '+days+' · '+
    esc(r.start)+'–'+esc(r.end)+' · '+r.quota_min+' 分钟</div></div>'+
    '<button class="btn gray" onclick="togSp('+i+')">'+(r.enabled?'停用':'启用')+'</button>'+
    '<button class="btn gray" onclick="delSp('+i+')">删除</button></div>';
}

function load(){
  getJSON('/api/status').then(function(d){
    if(!d||!d.ok)return;
    S=d;
    document.getElementById('pwwarn').style.display=d.pw_default?'block':'none';
    document.getElementById('dn').textContent=d.devices.length;
    document.getElementById('qnote').textContent=
      '（今天'+d.today.label+'，每台额度 '+d.today.quota+' 分钟）';
    document.getElementById('list').innerHTML=d.devices.map(rowHtml).join('')||
      '<div class="mut">还没有设备，在下面登记一台</div>';
    var s=d.schedule||{};
    document.getElementById('sEn').checked=!!s.enforce;
    document.getElementById('sWd').value=s.weekday_min;
    document.getElementById('sWe').value=s.weekend_min;
    document.getElementById('sHd').value=(s.holidays||[]).join(',');
    document.getElementById('nEn').checked=s.night_block!==false;
    document.getElementById('nHr').value=(s.night_hour==null?1:s.night_hour);
    document.getElementById('splist').innerHTML=(s.special||[]).map(spRow).join('')||
      '<div class="mut">还没有特殊时段</div>';
    var sel=document.getElementById('spIp');
    var cur=sel.value;
    sel.innerHTML='<option value="*">全部设备</option>'+d.devices.map(function(x){
      return '<option value="'+x.ip+'">'+esc(x.name)+' ('+x.ip+')</option>'}).join('');
    if(cur)sel.value=cur;
    var dd=document.getElementById('spDays');
    if(!dd.dataset.built){
      var h='';
      for(var i=1;i<=7;i++)h+='<label><input type="checkbox" value="'+i+'"'+(i===7?' checked':'')+'>'+WD[i]+'</label>';
      dd.innerHTML=h; dd.dataset.built='1';
    }
  });
}
function op(a,ip){api('/api/'+a,{ip:ip}).then(load)}
function grant(ip,m){api(m>0?'/api/grant':'/api/allow',m>0?{ip:ip,minutes:m}:{ip:ip}).then(load)}
function gop(a){
  if(a==='block'&&!confirm('把全部受管设备断网？'))return;
  api('/api/global',{action:a}).then(load);
}
function addDev(){
  var ip=document.getElementById('nip').value.trim(),nm=document.getElementById('nnm').value.trim();
  if(!ip){alert('请填设备 IP');return}
  api('/api/register',{ip:ip,name:nm||ip}).then(function(d){
    if(!d.ok){alert(d.error||'登记失败');return}
    document.getElementById('nip').value='';document.getElementById('nnm').value='';load()});
}
function saveDev(oldip){
  var nm=document.getElementById('eN').value.trim(),ni=document.getElementById('eI').value.trim();
  api('/api/update',{ip:oldip,new_ip:ni,name:nm}).then(function(d){
    if(!d.ok){alert(d.error||'保存失败');return}
    ED=null;load()});
}
function delDev(ip){
  if(!confirm('删除 '+ip+' ？（同时断网并移除计数规则）'))return;
  api('/api/delete',{ip:ip}).then(load);
}
function saveSch(){
  api('/api/schedule',{enforce:document.getElementById('sEn').checked,
    weekday_min:+document.getElementById('sWd').value,
    weekend_min:+document.getElementById('sWe').value,
    holidays:document.getElementById('sHd').value,
    night_block:document.getElementById('nEn').checked,
    night_hour:+document.getElementById('nHr').value}).then(function(d){
      if(!d.ok)alert(d.error||'保存失败');load()});
}
function addSp(){
  var days=[];document.querySelectorAll('#spDays input:checked').forEach(function(c){days.push(+c.value)});
  var r={name:document.getElementById('spName').value.trim()||'特殊时段',
    ip:document.getElementById('spIp').value,days:days,
    start:document.getElementById('spStart').value,end:document.getElementById('spEnd').value,
    quota_min:+document.getElementById('spQ').value||60,enabled:true};
  if(!days.length){alert('至少选一天');return}
  if(r.start>=r.end){alert('结束时间要晚于开始时间');return}
  var arr=(S.schedule.special||[]).concat([r]);
  api('/api/schedule',{special:arr}).then(function(d){
    if(!d.ok){alert(d.error||'添加失败');return}
    document.getElementById('spName').value='';load()});
}
function togSp(i){var arr=S.schedule.special.slice();arr[i].enabled=!arr[i].enabled;
  api('/api/schedule',{special:arr}).then(load)}
function delSp(i){if(!confirm('删除这条特殊时段？'))return;
  var arr=S.schedule.special.slice();arr.splice(i,1);
  api('/api/schedule',{special:arr}).then(load)}
function chpw(){
  api('/api/password',{old:document.getElementById('pwOld').value,
    new:document.getElementById('pwNew').value}).then(function(d){
      var m=document.getElementById('pwmsg');
      if(d.ok){m.textContent='密码已修改，下次登录用新密码';document.getElementById('pwOld').value='';
        document.getElementById('pwNew').value='';load()}
      else{m.textContent=d.error||'修改失败'}});
}
function logout(){api('/api/logout',{}).then(function(){location.href='/admin'})}

/* ---------------- 流量曲线 ---------------- */
function mkRng(){
  var arr=[[1,'1h'],[2,'2h'],[4,'4h'],[12,'12h'],[24,'24h'],[48,'48h']];
  document.getElementById('rng').innerHTML=arr.map(function(a){
      return '<button class="btn '+(Math.abs(CH.span-a[0]*3600)<1?'':'gray')+
             '" onclick="setSpan('+a[0]*3600+')">'+a[1]+'</button>'}).join('')+
    '<button class="btn gray" onclick="zoom(0.5)">放大 ＋</button>'+
    '<button class="btn gray" onclick="zoom(2)">缩小 －</button>';
}
function setSpan(s){CH.span=s;if(!CH.end)CH.end=CH.now;mkRng();draw();}
function zoom(f){var s=CH.span*f;s=Math.max(600,Math.min(48*3600,s));CH.span=s;mkRng();draw();}
function clampEnd(){
  if(!CH.now)return;
  if(!CH.end||CH.end>CH.now)CH.end=CH.now;
  if(CH.end-CH.span<CH.now-48*3600)CH.end=CH.now-48*3600+CH.span;
}
function loadHist(){
  getJSON('/api/history?hours=48').then(function(d){
    if(!d||!d.ok)return;
    CH.series=d.series||{};CH.now=d.now;
    if(!CH.end||CH.end<CH.now-48*3600)CH.end=CH.now;
    clampEnd();mkRng();draw();
  });
}
function pad2(n){return (n<10?'0':'')+n}
function draw(){
  var cv=document.getElementById('cv'); if(!cv)return;
  var dpr=window.devicePixelRatio||1;
  var W=Math.max(280,cv.clientWidth||600), H=230;
  cv.width=Math.round(W*dpr); cv.height=Math.round(H*dpr);
  cv.style.height=H+'px';
  var g=cv.getContext('2d'); g.setTransform(dpr,0,0,dpr,0,0);
  g.clearRect(0,0,W,H);
  var pl=56,pr=8,pt=8,pb=24, w=W-pl-pr, h=H-pt-pb;
  var t0=CH.end-CH.span, t1=CH.end;
  var ips=Object.keys(CH.series), ymax=1, any=false;
  ips.forEach(function(ip){var s=CH.series[ip];
    for(var i=0;i<s.in.length;i++){
      var t=s.in[i][0]; if(t<t0||t>t1)continue;
      var v=(s.in[i][1]||0)+(s.out[i][1]||0); if(v>ymax)ymax=v; any=true;}});
  if(!any)ymax=1024;
  var mag=Math.pow(10,Math.floor(Math.log(ymax)/Math.LN10));
  var step=mag*(ymax/mag<2?0.5:ymax/mag<5?1:2);
  ymax=Math.ceil(ymax/step)*step;
  function X(t){return pl+(t-t0)/CH.span*w}
  function Y(v){return pt+h-(v/ymax)*h}
  /* 网格 + Y 轴 */
  g.font='11px -apple-system,sans-serif'; g.textBaseline='middle';
  for(var k=0;k<=4;k++){
    var v=ymax*k/4, y=Y(v);
    g.strokeStyle=k===0?'#3a4553':'#222a34'; g.lineWidth=1;
    g.beginPath(); g.moveTo(pl,y); g.lineTo(pl+w,y); g.stroke();
    g.fillStyle='#7c8899'; g.textAlign='right';
    g.fillText(v>=1024?(v/1024).toFixed(v>=10240?0:1)+'K':'0', pl-6, y);
  }
  g.fillStyle='#7c8899'; g.textAlign='left'; g.fillText('B/分', 4, pt+6);
  /* X 轴时间刻度 */
  var nt=Math.max(2,Math.min(7,Math.floor(w/78)));
  g.textAlign='center'; g.textBaseline='top';
  for(var j=0;j<=nt;j++){
    var tt=t0+CH.span*j/nt, x=X(tt), dt=new Date(tt*1000);
    g.strokeStyle='#1c232c'; g.beginPath(); g.moveTo(x,pt); g.lineTo(x,pt+h); g.stroke();
    var lab=CH.span>=12*3600?((dt.getMonth()+1)+'/'+dt.getDate()+' '+pad2(dt.getHours())+'时')
                            :(pad2(dt.getHours())+':'+pad2(dt.getMinutes()));
    g.fillStyle='#7c8899';
    if(j===0){g.textAlign='left';g.fillText(lab,pl,pt+h+6);g.textAlign='center'}
    else if(j===nt){g.textAlign='right';g.fillText(lab,pl+w,pt+h+6);g.textAlign='center'}
    else g.fillText(lab,x,pt+h+6);
  }
  /* 曲线 */
  var legend='';
  ips.forEach(function(ip,idx){
    var s=CH.series[ip], col=COLORS[idx%COLORS.length], n=0, sum=0, mx=0;
    g.strokeStyle=col; g.lineWidth=1.8; g.lineJoin='round';
    g.beginPath(); var started=false;
    for(var i=0;i<s.in.length;i++){
      var t=s.in[i][0]; if(t<t0||t>t1)continue;
      var v=(s.in[i][1]||0)+(s.out[i][1]||0);
      if(!started){g.moveTo(X(t),Y(v));started=true}else g.lineTo(X(t),Y(v));
      n++; sum+=v; if(v>mx)mx=v;
    }
    g.stroke();
    legend+='<span class="lg"><i style="background:'+col+'"></i>'+esc(s.name)+
      (n?' <b>均 '+fmtRate(sum/n)+' · 峰 '+fmtRate(mx)+'</b>':'')+'</span>';
  });
  document.getElementById('legend').innerHTML=legend||'<span class="mut">还没有采样数据（每 60 秒一条）</span>';
}
(function(){
  var cv=document.getElementById('cv'); if(!cv)return;
  var drag=null;
  cv.addEventListener('wheel',function(e){
    e.preventDefault();
    var r=cv.getBoundingClientRect(), x=(e.clientX-r.left)/r.width;
    var ns=CH.span*(e.deltaY>0?1.2:1/1.2);
    ns=Math.max(600,Math.min(48*3600,ns));
    CH.end+=(CH.span-ns)*x; CH.span=ns; clampEnd(); mkRng(); draw();
  },{passive:false});
  cv.addEventListener('pointerdown',function(e){
    drag={x:e.clientX,end:CH.end}; try{cv.setPointerCapture(e.pointerId)}catch(_){}});
  cv.addEventListener('pointermove',function(e){
    if(!drag)return;
    var w=cv.clientWidth||600;
    CH.end=drag.end-(e.clientX-drag.x)/w*CH.span; clampEnd(); draw();
  });
  cv.addEventListener('pointerup',function(){drag=null});
  cv.addEventListener('pointercancel',function(){drag=null});
  cv.addEventListener('dblclick',function(){CH.span=4*3600;CH.end=CH.now;mkRng();draw()});
  window.addEventListener('resize',function(){draw()});
})();

load();setInterval(load,4000);
loadHist();setInterval(loadHist,60000);
</script></body></html>"""

KID = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>上网</title>
<style>__CSS__</style></head><body><a class="adm" href="/admin">管理</a><div class="kid" id="k">—</div>
<script>
var END=0;
function fmtL(s){var m=Math.floor(s/60),x=s%60;return m+':'+(x<10?'0':'')+x}
function api(p,b){return fetch(p,{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify(b||{})}).then(function(r){return r.json()})}
function tick(){
  var el=document.getElementById('cd');
  if(!el||!END)return;
  var s=Math.max(0,Math.round(END-Date.now()/1000));
  el.textContent=fmtL(s);
  if(s<=0){END=0;load();}
}
setInterval(tick,1000);
function load(){
 fetch('/api/me').then(function(r){return r.json()}).then(function(d){
  var box=document.getElementById('k');
  if(!d.ok){box.innerHTML='<div class="big">还没有配置设备</div>';return}
  var x=d.device, q=d.quota;
  var head='<div class="mut">'+x.name+' · '+q.label+'</div>';
  if(!x.blocked){
    if(x.left_sec>0){
      END=Date.now()/1000+x.left_sec;
      box.innerHTML=head+'<div class="big">可以用</div><div class="cd" id="cd">'+fmtL(x.left_sec)+'</div>'+
        '<button onclick="stop()">现在结束</button>'+
        '<div class="mut" style="margin-top:10px">今天已用 '+q.used_min+' 分钟 · 额度 '+q.quota_min+'</div>';
    }else{
      END=0;
      box.innerHTML=head+'<div class="big">可以用</div>'+
        '<div class="mut" style="margin-bottom:16px">'+
        (q.kind==='off'?'家长未启用时长限制':'家长已放行（不限时）')+'</div>'+
        '<button onclick="stop()">现在结束</button>';
    }
  }else if(q.kind==='off'){
    box.innerHTML=head+'<div class="big">可以用</div>'+
      '<div class="mut" style="margin-bottom:16px">家长未启用时长限制</div>';
  }else if(q.remain_min<=0){
    box.innerHTML=head+'<div class="big">今天用完了</div>'+
      '<div class="mut" style="margin-bottom:18px">已用 '+q.used_min+' / 额度 '+q.quota_min+' 分钟，明天再来</div>';
  }else{
    END=0;
    box.innerHTML=head+'<div class="big">现在不能用</div>'+
      '<div class="mut" style="margin-bottom:16px">今天还剩 '+q.remain_min+' 分钟（额度 '+q.quota_min+'）</div>'+
      '<button onclick="start()">开始上网（'+q.remain_min+' 分钟）</button>';
  }
 });
}
function start(){api('/api/start',{}).then(function(d){if(!d.ok)alert(d.error||'');load()})}
function stop(){api('/api/stop',{}).then(load)}
load();setInterval(load,5000);
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # ------------------------------------------------------------- 基础
    def _send(self, code, body, ctype="text/html; charset=utf-8", cookie=""):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, o, code=200):
        self._send(code, json.dumps(o, ensure_ascii=False), "application/json; charset=utf-8")

    def _token(self):
        c = self.headers.get("Cookie") or ""
        for part in c.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "ngadm":
                return v
        return ""

    def _authed(self):
        exp = SESS.get(self._token(), 0)
        if exp > time.time():
            return True
        return False

    def _who(self):
        """请求来源 IP（默认页按它认是哪台设备）"""
        try:
            return self.client_address[0]
        except Exception:
            return ""

    # ------------------------------------------------------------- GET
    def do_GET(self):
        p = urlparse(self.path).path
        if p == "/admin":
            if not self._authed():
                return self._send(200, LOGIN.replace("__CSS__", CSS))
            d = load()
            body = (ADMIN.replace("__CSS__", CSS)
                         .replace("__VER__", VERSION)
                         .replace("__IFACE__", IFACE)
                         .replace("__UP__", str(int(time.time() - STARTED) // 60) + " 分钟")
                         .replace("__N__", str(len(d["devices"])))
                         .replace("__V6__", "已关闭（net.ipv6.conf.all.disable_ipv6=1）"))
            return self._send(200, body)
        if p in ("/", "/kid"):
            return self._send(200, KID.replace("__CSS__", CSS))
        if p == "/healthz":
            return self._json({"ok": True})
        if p == "/api/status":
            if not self._authed():
                return self._json({"ok": False, "error": "需要登录"}, 401)
            try:
                d = load()
                q, label = quota_for_day(d)
                return self._json({"ok": True, "devices": device_view(),
                                   "schedule": d["schedule"], "pw_default": bool(d["admin"].get("default")),
                                   "today": {"quota": q, "label": label},
                                   "version": VERSION, "iface": IFACE, "uptime": int(time.time() - STARTED)})
            except Exception as e:
                return self._json({"ok": False, "devices": [], "error": str(e)})
        if p == "/api/history":
            if not self._authed():
                return self._json({"ok": False, "error": "需要登录"}, 401)
            qs = parse_qs(urlparse(self.path).query)
            try:
                hours = float((qs.get("hours") or ["48"])[0])
            except Exception:
                hours = 48.0
            hours = max(0.25, min(48.0, hours))
            d = load()
            names = {x["ip"]: x.get("name", x["ip"]) for x in d["devices"]}
            now = time.time()
            lo = now - hours * 3600
            hard = now - 48 * 3600
            series = {}
            try:
                with open(HIST, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            o = json.loads(line)
                        except Exception:
                            continue
                        t = o.get("t", 0)
                        if t < hard or t < lo:
                            continue
                        for ip, pair in (o.get("v") or {}).items():
                            if ip not in names:
                                continue
                            s2 = series.setdefault(ip, {"name": names[ip], "in": [], "out": []})
                            s2["in"].append([t, pair[0]])
                            s2["out"].append([t, pair[1]])
            except FileNotFoundError:
                pass
            return self._json({"ok": True, "hours": hours, "now": int(now), "series": series})
        if p == "/api/me":
            return self._api_me()
        return self._send(404, "not found")

    def _pick_dev(self, d, ip_hint=""):
        """默认页认设备：优先请求来源 IP（真机可用），其次显式 ip（调试），最后第一台。"""
        for cand in (self._who(), ip_hint, ""):
            dev = find_dev(d, cand)
            if dev:
                return dev
        if d["devices"]:
            return d["devices"][0]
        return None

    def _api_me(self):
        qs = parse_qs(urlparse(self.path).query)
        d = load()
        with LOCK:
            dev = self._pick_dev(d, (qs.get("ip") or [""])[0])
            if not dev:
                return self._json({"ok": False, "error": "还没有受管设备"})
            st = dev_state(d, dev)
            bl = blocked_map()
            return self._json({"ok": True,
                               "device": {"ip": dev["ip"], "name": dev.get("name", dev["ip"]),
                                          "blocked": dev["ip"] in bl,
                                          "left_sec": max(0, int(dev.get("until", 0) - time.time()))},
                               "quota": st})

    # ------------------------------------------------------------- POST
    def do_POST(self):
        p = urlparse(self.path).path
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        except Exception:
            body = {}
        if p == "/api/login":
            return self._api_login(body)
        if p in ("/api/me", "/api/start", "/api/stop"):
            with LOCK:
                return self._api_kid(p, body)
        if p == "/api/logout":
            SESS.pop(self._token(), None)
            return self._send(200, json.dumps({"ok": True}), "application/json",
                              cookie="ngadm=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
        if not self._authed():
            return self._json({"ok": False, "error": "需要登录"}, 401)
        with LOCK:
            return self._api_admin(p, body)

    def _api_login(self, body):
        ip = self._who()
        f = FAILS.get(ip) or [0, 0]
        if f[1] > time.time():
            return self._json({"ok": False, "error": "试错太多，请等 %d 秒" % int(f[1] - time.time())}, 429)
        d = load()
        a = d["admin"]
        if _hash(body.get("password", ""), a["salt"]) == a["hash"]:
            FAILS.pop(ip, None)
            tok = secrets.token_hex(16)
            SESS[tok] = time.time() + SESS_TTL
            return self._send(200, json.dumps({"ok": True, "default": bool(a.get("default"))}),
                              "application/json",
                              cookie="ngadm=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax" % (tok, SESS_TTL))
        f[0] += 1
        if f[0] >= 5:
            f[0], f[1] = 0, time.time() + 30
        FAILS[ip] = f
        return self._json({"ok": False, "error": "密码不对"}, 401)

    # ------------------------------------------------------------- 孩子端
    def _api_kid(self, p, body):
        d = load()
        dev = self._pick_dev(d, (body.get("ip") or "").strip())
        if not dev:
            return self._json({"ok": False, "error": "还没有受管设备"})
        ip = dev["ip"]
        now = time.time()
        if p == "/api/me":
            st = dev_state(d, dev)
            return self._json({"ok": True, "device": {"ip": ip, "name": dev.get("name", ip)},
                               "quota": st})
        if p == "/api/start":
            st = dev_state(d, dev)
            if st["kind"] == "off":
                dev["until"] = 0
                save(d)
                ngctl("allow", ip)
                return self._json({"ok": True, "minutes": 0, "note": "未启用时长限制"})
            if dev.get("until", 0) > now:
                return self._json({"ok": False, "error": "已经开始了"})
            if st["remain_min"] <= 0:
                return self._json({"ok": False, "error": "今天的时间已用完"})
            minutes = int(st["remain_min"])
            if st["kind"] == "special":
                sp = active_special(d, ip, now)
                key = "%s:%s" % ((sp or {}).get("id", "sp"), today())
                sp_used = dev.setdefault("sp_used", {})
                sp_used[key] = int(sp_used.get(key, 0)) + minutes
            else:
                dev["used_min"] = int(dev.get("used_min", 0)) + minutes
            dev["until"] = int(now) + minutes * 60
            dev["grant"] = minutes
            save(d)
            rc, out, err = ngctl("allow", ip)
            return self._json({"ok": rc == 0, "minutes": minutes, "msg": out or err})
        if p == "/api/stop":
            u = int(dev.get("until") or 0)
            if u > now:
                refund = min(int(dev.get("grant") or 0), int(round((u - now) / 60.0)))
                if refund > 0:
                    st = dev_state(d, dev)
                    if st["kind"] == "special":
                        sp = active_special(d, ip, now)
                        key = "%s:%s" % ((sp or {}).get("id", "sp"), today())
                        sp_used = dev.setdefault("sp_used", {})
                        sp_used[key] = max(0, int(sp_used.get(key, 0)) - refund)
                    else:
                        dev["used_min"] = max(0, int(dev.get("used_min", 0)) - refund)
            dev["until"] = 0
            dev["grant"] = 0
            save(d)
            ngctl("block", ip, "--reason", "stop")
            return self._json({"ok": True})
        return self._json({"ok": False, "error": "bad"}, 400)

    # ------------------------------------------------------------- 管理端
    def _api_admin(self, p, body):
        d = load()
        ip = (body.get("ip") or "").strip()

        if p == "/api/register":
            if not ip:
                return self._json({"ok": False, "error": "缺少 ip"})
            if find_dev(d, ip):
                find_dev(d, ip)["name"] = (body.get("name") or "").strip() or find_dev(d, ip)["name"]
                save(d)
                return self._json({"ok": True, "existed": True})
            dev = {"ip": ip, "name": (body.get("name") or "").strip() or ip,
                   "until": 0, "used_min": 0, "day": today(), "grant": 0, "sp_used": {}}
            d["devices"].append(dev)
            save(d)
            ngctl("acct", ip)
            ngctl("block", ip, "--reason", "registered")
            return self._json({"ok": True})

        if p == "/api/update":
            dev = find_dev(d, ip)
            if not dev:
                return self._json({"ok": False, "error": "设备不存在"})
            nm = (body.get("name") or "").strip()
            if nm:
                dev["name"] = nm
            ni = (body.get("new_ip") or "").strip()
            if ni and ni != ip:
                if find_dev(d, ni):
                    return self._json({"ok": False, "error": "新 IP 已被另一台设备占用"})
                was_blocked = ip in blocked_map()
                ngctl("unacct", ip)
                dev["ip"] = ni
                save(d)
                ngctl("acct", ni)
                if was_blocked:
                    ngctl("block", ni, "--reason", "registered")
            save(d)
            return self._json({"ok": True})

        if p == "/api/delete":
            dev = find_dev(d, ip)
            if not dev:
                return self._json({"ok": False, "error": "设备不存在"})
            ngctl("unacct", ip)
            ngctl("allow", ip)
            d["devices"] = [x for x in d["devices"] if x.get("ip") != ip]
            save(d)
            return self._json({"ok": True})

        if p == "/api/grant":
            dev = find_dev(d, ip)
            if not dev:
                return self._json({"ok": False, "error": "设备不存在"})
            try:
                m = int(body.get("minutes") or 0)
            except Exception:
                m = 0
            if m <= 0:
                return self._json({"ok": False, "error": "分钟数不对"})
            dev["until"] = int(time.time()) + m * 60
            dev["grant"] = m
            save(d)
            rc, out, err = ngctl("allow", ip)
            return self._json({"ok": rc == 0, "minutes": m, "msg": out or err})

        if p == "/api/global":
            act = body.get("action") or "block"
            cnt = 0
            for dev in d["devices"]:
                if act == "allow":
                    rc, out, err = ngctl("allow", dev["ip"])
                else:
                    rc, out, err = ngctl("block", dev["ip"], "--reason", "global")
                dev["until"] = 0
                dev["grant"] = 0
                if rc == 0:
                    cnt += 1
            save(d)
            return self._json({"ok": True, "action": act, "count": cnt})

        if p == "/api/block":
            rc, out, err = ngctl("block", ip, "--reason", body.get("reason") or "panel")
            dev = find_dev(d, ip)
            if dev:
                dev["until"] = 0
                dev["grant"] = 0
                save(d)
            return self._json({"ok": rc == 0, "msg": out or err})

        if p == "/api/allow":
            rc, out, err = ngctl("allow", ip)
            dev = find_dev(d, ip)
            if dev:
                dev["until"] = 0
                dev["grant"] = 0
                save(d)
            return self._json({"ok": rc == 0, "msg": out or err})

        if p == "/api/schedule":
            s = d["schedule"]
            try:
                if "weekday_min" in body:
                    s["weekday_min"] = max(0, min(1440, int(body["weekday_min"])))
                if "weekend_min" in body:
                    s["weekend_min"] = max(0, min(1440, int(body["weekend_min"])))
                if "enforce" in body:
                    s["enforce"] = bool(body["enforce"])
                if "night_block" in body:
                    s["night_block"] = bool(body["night_block"])
                if "night_hour" in body:
                    s["night_hour"] = max(0, min(23, int(body["night_hour"])))
                if "holidays" in body:
                    raw = body["holidays"]
                    if isinstance(raw, str):
                        raw = raw.replace("，", ",").split(",")
                    s["holidays"] = sorted({x.strip() for x in raw if x and x.strip()})
                if "special" in body:
                    out = []
                    for i, r in enumerate(body["special"] or []):
                        days = sorted({int(x) for x in (r.get("days") or []) if 1 <= int(x) <= 7})
                        st, en = str(r.get("start", ""))[:5], str(r.get("end", ""))[:5]
                        if not days or not st or not en:
                            return self._json({"ok": False, "error": "特殊时段缺星期/时间"})
                        out.append({"id": r.get("id") or ("sp%d" % i),
                                    "name": (r.get("name") or "特殊时段")[:24],
                                    "ip": (r.get("ip") or "*")[:40],
                                    "days": days, "start": st, "end": en,
                                    "quota_min": max(1, min(1440, int(r.get("quota_min") or 60))),
                                    "enabled": bool(r.get("enabled", True))})
                    s["special"] = out
            except (TypeError, ValueError) as e:
                return self._json({"ok": False, "error": "参数不对: %s" % e})
            save(d)
            return self._json({"ok": True, "schedule": s})

        if p == "/api/password":
            old, new = body.get("old", ""), body.get("new", "")
            a = d["admin"]
            if _hash(old, a["salt"]) != a["hash"]:
                return self._json({"ok": False, "error": "当前密码不对"})
            if len(str(new)) < 4:
                return self._json({"ok": False, "error": "新密码至少 4 位"})
            a["salt"] = secrets.token_hex(8)
            a["hash"] = _hash(new, a["salt"])
            a["default"] = False
            save(d)
            return self._json({"ok": True})

        return self._json({"ok": False, "error": "not found"}, 404)


IFACE = os.environ.get("NG_IFACE") or "eth0"


def enforcer():
    """额度到点自动断网 + 跨天归零"""
    while True:
        try:
            with LOCK:
                d = load()
                now = time.time()
                changed = False
                sch = d["schedule"]
                # 每天（默认 01:00）全部断网；跨天或开关变化都不会重复执行
                if sch.get("night_block", True):
                    nh = int(sch.get("night_hour", 1))
                    if time.localtime(now).tm_hour >= nh and sch.get("last_night") != today(now):
                        for dev in d["devices"]:
                            ngctl("block", dev["ip"], "--reason", "night")
                            dev["until"] = 0
                            dev["grant"] = 0
                        sch["last_night"] = today(now)
                        changed = True
                for dev in d["devices"]:
                    if dev.get("day") != today(now):
                        ngctl("block", dev["ip"], "--reason", "new-day")
                        dev["day"] = today(now)
                        dev["used_min"] = 0
                        dev["until"] = 0
                        dev["grant"] = 0
                        changed = True
                        continue
                    u = int(dev.get("until") or 0)
                    if u and now >= u:
                        ngctl("block", dev["ip"], "--reason", "quota-end")
                        dev["until"] = 0
                        dev["grant"] = 0
                        changed = True
                sample_history(d, now)
                if changed:
                    save(d)
        except Exception:
            pass
        time.sleep(5)


def main():
    global IFACE
    IFACE = subprocess.run([sys.executable, NGCTL, "iface"],
                           capture_output=True, text=True).stdout.strip() or IFACE
    d = load()
    save(d)          # 首次启动把默认密码/默认规则落盘
    st0 = stats_map()
    for dev in d["devices"]:
        cur = st0.get(dev.get("ip", "")) or {}
        COUNTERS[dev["ip"]] = [int(cur.get("in", 0)), int(cur.get("out", 0))]
    threading.Thread(target=enforcer, daemon=True).start()
    print("netguard 面板启动: http://0.0.0.0:%d/admin  （出口 %s）" % (PORT, IFACE), flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()


if __name__ == "__main__":
    main()
