#!/bin/bash
# 容器内验证 ngpanel.py v0.2：登录鉴权 / 设备增删改 / 全局时长 / 特殊时段(网课) / 到点断
set -u
PASS=0; FAIL=0
ok(){ echo "  ✅ $1"; PASS=$((PASS+1)); }
bad(){ echo "  ❌ $1"; FAIL=$((FAIL+1)); }
chk(){ [ "$2" = "$3" ] && ok "$1" || bad "$1 (期望 $3，实际 $2)"; }
has(){ echo "$2" | grep -q "$3" && ok "$1" || bad "$1（没找到 $3）"; }

# 先用官方源；在国内拉不动就自动换阿里云镜像重试
apk add --no-cache iproute2 nftables iputils python3 conntrack-tools >/dev/null 2>&1 || {
  sed -i "s#dl-cdn.alpinelinux.org#mirrors.aliyun.com#g" /etc/apk/repositories
  apk add --no-cache iproute2 nftables iputils python3 conntrack-tools >/dev/null 2>&1
}

for n in router box client www br-lan; do ip netns del $n 2>/dev/null; ip link del $n 2>/dev/null; done
ip link add br-lan type bridge && ip link set br-lan up
for n in router box client www; do ip netns add $n; done
pair(){ ip link add $4 type veth peer name $2 netns $1; ip link set $4 master br-lan && ip link set $4 up
        ip netns exec $1 ip link set lo up; ip netns exec $1 ip addr add $3 dev $2; ip netns exec $1 ip link set $2 up; }
pair router r0 192.168.1.1/24 hr
pair box    e0 192.168.1.250/24 hb
pair client c0 192.168.1.104/24 hc
ip link add wr type veth peer name w0 netns www
ip link set wr netns router && ip netns exec router ip addr add 10.9.9.1/24 dev wr && ip netns exec router ip link set wr up
ip netns exec www ip link set lo up; ip netns exec www ip addr add 10.9.9.9/24 dev w0; ip netns exec www ip link set w0 up
ip netns exec box ip route add default via 192.168.1.1
ip netns exec client ip route add default via 192.168.1.250
ip netns exec router sysctl -qw net.ipv4.ip_forward=1
ip netns exec router nft add table ip rtrnat
ip netns exec router nft 'add chain ip rtrnat rpost { type nat hook postrouting priority 100 ; }'
ip netns exec router nft 'add rule ip rtrnat rpost oifname "wr" masquerade'

cat > /tmp/q.py <<'PY'
import sys, urllib.request, urllib.error, http.cookiejar
jar = http.cookiejar.MozillaCookieJar("/tmp/cj.txt")
try: jar.load(ignore_discard=True, ignore_expires=True)
except Exception: pass
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
url = sys.argv[1]
data = sys.argv[2] if len(sys.argv) > 2 else None
req = urllib.request.Request(url, data=(data.encode() if data else None),
        headers={"Content-Type": "application/json"})
try:
    r = op.open(req, timeout=8); code = r.status; body = r.read().decode()
except urllib.error.HTTPError as e:
    code = e.code; body = e.read().decode()
except Exception as e:
    code = 0; body = str(e)
try: jar.save(ignore_discard=True, ignore_expires=True)
except Exception: pass
print(code, body)
PY
Q(){ ip netns exec box python3 /tmp/q.py "$@"; }
J(){ ip netns exec box python3 -c 'import json,sys;d=json.load(sys.stdin);print(eval(sys.argv[1]))' "$1"; }
body(){ cut -d' ' -f2-; }
WDAY=$(python3 -c 'import time;print(time.localtime().tm_wday+1)')
TODAY=$(date +%F)

ip netns exec box python3 /t/ngctl.py init --iface e0 >/dev/null 2>&1
echo '{"devices":[]}' > /tmp/devices.json
rm -f /tmp/cj.txt
rm -f /tmp/history.jsonl
ip netns exec box env NG_PORT=8080 NG_DEVICES=/tmp/devices.json NG_IFACE=e0 \
  NG_HISTORY=/tmp/history.jsonl NG_SAMPLE_SEC=2 \
  setsid python3 /t/ngpanel.py >/tmp/panel.log 2>&1 &
sleep 3

echo "== 1. 没登录：管理接口 401、/admin 是登录页"
Q http://127.0.0.1:8080/healthz | grep -q '"ok": true' && ok "healthz" || bad "healthz"
chk "/api/status 未登录=401" "$(Q http://127.0.0.1:8080/api/status | cut -d' ' -f1)" "401"
has "/admin 未登录出登录页" "$(Q http://127.0.0.1:8080/admin)" "管理密码"
Q http://127.0.0.1:8080/ >/dev/null
chk "默认页不需要登录" "$(Q http://127.0.0.1:8080/ | head -1 | cut -d' ' -f1)" "200"

echo "== 2. 登录（默认密码 1234）"
chk "错密码 401" "$(Q http://127.0.0.1:8080/api/login '{"password":"0000"}' | cut -d' ' -f1)" "401"
has "默认密码能登进去" "$(Q http://127.0.0.1:8080/api/login '{"password":"1234"}')" '"ok": true'
R=$(Q http://127.0.0.1:8080/api/status); chk "登录后 /api/status 200" "$(echo "$R" | cut -d' ' -f1)" "200"
has "/api/status 报默认密码标记" "$R" '"pw_default": true'
has "/admin 登录后是管理页" "$(Q http://127.0.0.1:8080/admin)" "全局时长限制"

echo "== 3. 全局时长设置（平时/节假日/指定节假日）"
Q http://127.0.0.1:8080/api/schedule '{"weekday_min":1,"weekend_min":2,"enforce":true}' | grep -q '"ok": true' && ok "保存 schedule" || bad "保存 schedule"
Q http://127.0.0.1:8080/api/schedule "{\"holidays\":\"$TODAY\"}" >/dev/null
chk "指定节假日 → 用节假日额度 2" "$(Q http://127.0.0.1:8080/api/status | body | J 'd["today"]["quota"]')" "2"
Q http://127.0.0.1:8080/api/schedule '{"weekday_min":1,"weekend_min":1,"holidays":""}' >/dev/null
chk "平时/节假日都设 1 分钟" "$(Q http://127.0.0.1:8080/api/status | body | J 'd["today"]["quota"]')" "1"

echo "== 4. 登记设备：默认断网 + 加计数规则"
Q http://127.0.0.1:8080/api/register '{"ip":"192.168.1.104","name":"iPad"}' | grep -q '"ok": true' && ok "register" || bad "register"
ip netns exec box nft list chain inet ng ngacct | grep -q 192.168.1.104 && ok "计数规则已加" || bad "没加计数规则"
chk "登记后=断网中" "$(Q http://127.0.0.1:8080/api/status | body | J '1 if any(x["blocked"] for x in d["devices"]) else 0')" "1"
chk "登记后 client 上不了网" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "fail"

echo "== 5. 默认页「开始上网」：按剩余额度放行（不信客户端传的 minutes）"
R=$(Q http://127.0.0.1:8080/api/start '{"minutes":999}')
has "start ok" "$R" '"ok": true'
chk "只给剩余额度 1 分钟" "$(echo "$R" | body | J 'd["minutes"]')" "1"
chk "client 能上网" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "ok"
chk "/api/me 倒计时在跑" "$(Q http://127.0.0.1:8080/api/me | body | J '1 if d["device"]["left_sec"]>0 else 0')" "1"
chk "/api/me 已用 1/1" "$(Q http://127.0.0.1:8080/api/me | body | J 'str(d["quota"]["used_min"])+"/"+str(d["quota"]["quota_min"])')" "1/1"
has "重复点开始会被挡" "$(Q http://127.0.0.1:8080/api/start '{}')" '"ok": false'

echo "== 6. 「现在结束」：退还剩余时间 + 断网"
Q http://127.0.0.1:8080/api/stop '{}' | grep -q '"ok": true' && ok "stop" || bad "stop"
chk "client 已断网" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "fail"
chk "没用完的时间退回去了" "$(Q http://127.0.0.1:8080/api/me | body | J 'd["quota"]["used_min"]')" "0"

echo "== 7. 额度用尽 → 不能再开始"
python3 - <<'PY'
import json; p="/tmp/devices.json"; d=json.load(open(p)); d["devices"][0]["used_min"]=1; json.dump(d,open(p,"w"))
PY
has "额度已用完提示" "$(Q http://127.0.0.1:8080/api/start '{}')" "今天的时间已用完"
python3 - <<'PY'
import json; p="/tmp/devices.json"; d=json.load(open(p)); d["devices"][0]["used_min"]=0; json.dump(d,open(p,"w"))
PY

echo "== 8. 到点自动断（enforcer 5 秒轮询）"
Q http://127.0.0.1:8080/api/start '{}' >/dev/null
python3 - <<'PY'
import json,time; p="/tmp/devices.json"; d=json.load(open(p)); d["devices"][0]["until"]=int(time.time())-1; json.dump(d,open(p,"w"))
PY
sleep 8
chk "到点后已断网" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "fail"

echo "== 9. 特殊时段（网课）：命中时用它自己的额度，不占全局"
Q http://127.0.0.1:8080/api/schedule "{\"special\":[{\"name\":\"iPad 上网课\",\"ip\":\"192.168.1.104\",\"days\":[$WDAY],\"start\":\"00:00\",\"end\":\"23:59\",\"quota_min\":3}]}" | grep -q '"ok": true' && ok "加上网课时段" || bad "加上网课时段"
chk "命中网课 → kind=special、额度 3" "$(Q http://127.0.0.1:8080/api/me | body | J 'd["quota"]["kind"]+":"+str(d["quota"]["quota_min"])')" "special:3"
chk "网课标签" "$(Q http://127.0.0.1:8080/api/me | body | J 'd["quota"]["label"]')" "iPad 上网课"
R=$(Q http://127.0.0.1:8080/api/start '{}'); chk "网课时段放行 3 分钟" "$(echo "$R" | body | J 'd["minutes"]')" "3"
chk "网课期间能上网" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "ok"
Q http://127.0.0.1:8080/api/schedule '{"special":[]}' >/dev/null
chk "删掉时段 → 回到全局额度" "$(Q http://127.0.0.1:8080/api/me | body | J 'd["quota"]["kind"]')" "global"

echo "== 10. 修改设备（改名 + 改 IP）"
Q http://127.0.0.1:8080/api/update '{"ip":"192.168.1.104","name":"iPad Pro","new_ip":"192.168.1.105"}' | grep -q '"ok": true' && ok "update ok" || bad "update"
chk "状态里是新名字/新 IP" "$(Q http://127.0.0.1:8080/api/status | body | J 'd["devices"][0]["name"]+"@"+d["devices"][0]["ip"]')" "iPad Pro@192.168.1.105"
chk "计数规则跟着搬到新 IP" "$(ip netns exec box nft list chain inet ng ngacct | grep -c 192.168.1.105)" "2"
chk "旧 IP 的计数规则已删" "$(ip netns exec box nft list chain inet ng ngacct | grep -c 192.168.1.104)" "0"

echo "== 11. 删除设备"
Q http://127.0.0.1:8080/api/delete '{"ip":"192.168.1.105"}' | grep -q '"ok": true' && ok "delete ok" || bad "delete"
chk "设备表空了" "$(Q http://127.0.0.1:8080/api/status | body | J 'len(d["devices"])')" "0"
chk "计数规则也清干净" "$(ip netns exec box nft list chain inet ng ngacct | grep -c acct:)" "0"

echo "== 12. 修改密码（默认 1234 → abcd）"
Q http://127.0.0.1:8080/api/register '{"ip":"192.168.1.104","name":"iPad"}' >/dev/null
has "旧密码不对会拒绝" "$(Q http://127.0.0.1:8080/api/password '{"old":"0000","new":"abcd"}')" "当前密码不对"
has "太短会拒绝" "$(Q http://127.0.0.1:8080/api/password '{"old":"1234","new":"ab"}')" "至少 4 位"
has "改密码成功" "$(Q http://127.0.0.1:8080/api/password '{"old":"1234","new":"abcd"}')" '"ok": true'
Q http://127.0.0.1:8080/api/logout '{}' >/dev/null
chk "退出后 /api/status 401" "$(Q http://127.0.0.1:8080/api/status | cut -d' ' -f1)" "401"
chk "旧密码登不进" "$(Q http://127.0.0.1:8080/api/login '{"password":"1234"}' | cut -d' ' -f1)" "401"
has "新密码能登进 + 默认标记清掉" "$(Q http://127.0.0.1:8080/api/login '{"password":"abcd"}')" '"default": false'

echo "== 13. 页面渲染（管理端 / 默认页）"
A=$(Q http://127.0.0.1:8080/admin)
has "管理页：全局时长限制" "$A" "全局时长限制"
has "管理页：特殊时段" "$A" "特殊时段"
has "管理页：修改密码" "$A" "修改密码"
has "管理页：受管设备" "$A" "受管设备"
K=$(Q http://127.0.0.1:8080/)
has "默认页：开始上网" "$K" "开始上网"
has "默认页：右上角管理入口" "$K" 'href="/admin">管理'
has "/kid 也还在" "$(Q http://127.0.0.1:8080/kid)" 'href="/admin">管理'


echo "== 14. 单台快捷按钮：开/关、10/20/30/60 倒计时"
Q http://127.0.0.1:8080/api/grant '{"ip":"192.168.1.104","minutes":30}' >/dev/null
chk "grant 30 分钟后能上网" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "ok"
chk "状态里倒计时≈30 分钟" "$(Q http://127.0.0.1:8080/api/status | body | J '1 if 1500<d["devices"][0]["left_sec"]<=1800 else 0')" "1"
Q http://127.0.0.1:8080/api/block '{"ip":"192.168.1.104"}' >/dev/null
chk "关 之后上不了网" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "fail"
Q http://127.0.0.1:8080/api/allow '{"ip":"192.168.1.104"}' >/dev/null
chk "开 之后不限时（left_sec=0）" "$(Q http://127.0.0.1:8080/api/status | body | J 'd["devices"][0]["left_sec"]')" "0"
chk "开 之后能上网" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "ok"

echo "== 15. 全局开网 / 全局断网"
Q http://127.0.0.1:8080/api/register '{"ip":"192.168.1.105","name":"TV"}' >/dev/null
chk "全局断网 → 影响 2 台" "$(Q http://127.0.0.1:8080/api/global '{"action":"block"}' | body | J 'd["count"]')" "2"
chk "两台都被断" "$(Q http://127.0.0.1:8080/api/status | body | J 'sum(1 for x in d["devices"] if x["blocked"])')" "2"
chk "client 上不了网" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "fail"
chk "全局开网 → 影响 2 台" "$(Q http://127.0.0.1:8080/api/global '{"action":"allow"}' | body | J 'd["count"]')" "2"
chk "两台都放开" "$(Q http://127.0.0.1:8080/api/status | body | J 'sum(1 for x in d["devices"] if x["blocked"])')" "0"

echo "== 16. 每天定时全断（把时间点设成当前小时来触发）"
HOUR=$(date +%H); HOUR=$((10#$HOUR))
Q http://127.0.0.1:8080/api/schedule "{\"night_block\":true,\"night_hour\":$HOUR}" | grep -q '"ok": true' && ok "保存夜间断网时间" || bad "保存夜间断网时间"
python3 - <<'PYE'
import json
p = "/tmp/devices.json"
d = json.load(open(p))
d["schedule"].pop("last_night", None)
json.dump(d, open(p, "w"))
PYE
sleep 8
chk "到点后两台都被断" "$(Q http://127.0.0.1:8080/api/status | body | J 'sum(1 for x in d["devices"] if x["blocked"])')" "2"
chk "标记今天已执行" "$(python3 -c 'import json,time;d=json.load(open("/tmp/devices.json"));print(1 if d["schedule"].get("last_night")==time.strftime("%Y-%m-%d") else 0)')" "1"

echo "== 17. 流量采样 + 曲线数据 + 48 小时清理"
Q http://127.0.0.1:8080/api/global '{"action":"allow"}' >/dev/null
ip netns exec client ping -c6 -W1 10.9.9.9 >/dev/null 2>&1
sleep 6
chk "history.jsonl 已有多个采样点" "$(python3 -c 'print(1 if sum(1 for _ in open("/tmp/history.jsonl"))>=2 else 0)')" "1"
chk "/api/history 返回序列且带流量" "$(Q 'http://127.0.0.1:8080/api/history?hours=1' | body | J '1 if sum(sum(p[1] for p in v["in"])+sum(p[1] for p in v["out"]) for v in d["series"].values())>0 else 0')" "1"
python3 - <<'PYE'
import json, time
t = int(time.time()) - 49 * 3600
open("/tmp/history.jsonl", "a").write(json.dumps({"t": t, "v": {"192.168.1.104": [999, 999]}}) + "\n")
PYE
sleep 5
chk "超过 48 小时的老记录被删除" "$(python3 -c 'import json,time;rows=[json.loads(l) for l in open("/tmp/history.jsonl")];print(1 if rows and not any(r["t"]<time.time()-48*3600 for r in rows) else 0)')" "1"

echo "== 18. 默认页：倒计时（渲染 + 接口）"
Q http://127.0.0.1:8080/api/grant '{"ip":"192.168.1.104","minutes":10}' >/dev/null
chk "/api/me 给出 left_sec" "$(Q http://127.0.0.1:8080/api/me | body | J '1 if d["device"]["left_sec"]>500 else 0')" "1"
has "默认页有倒计时容器 #cd" "$(Q http://127.0.0.1:8080/)" 'id="cd"'
has "默认页有「家长已放行」文案" "$(Q http://127.0.0.1:8080/)" "家长已放行"

echo
echo "================ 结果：通过 $PASS 项，失败 $FAIL 项 ================"
echo "--- panel.log"; tail -5 /tmp/panel.log
[ $FAIL -eq 0 ] || exit 1
