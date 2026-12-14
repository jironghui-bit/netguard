#!/bin/bash
# 在容器里跑真实的 ngctl.py（产品代码），验证初始化/断网/放行/计数
set -u
PASS=0; FAIL=0
ok(){ echo "  ✅ $1"; PASS=$((PASS+1)); }
bad(){ echo "  ❌ $1"; FAIL=$((FAIL+1)); }
chk(){ [ "$2" = "$3" ] && ok "$1" || bad "$1 (期望 $3，实际 $2)"; }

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

NG="ip netns exec box python3 /t/ngctl.py"
echo "== 1. ngctl init（真实的安装动作）"
ip netns exec box $NG init --iface e0 2>&1 | sed 's/^/  /'
chk "verify 全绿" "$(ip netns exec box $NG verify >/dev/null 2>&1; echo $?)" "0"

echo "== 2. 放行时能上网"
chk "client → 外网" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "ok"

echo "== 3. ngctl block（产品代码断网）"
ip netns exec box $NG block 192.168.1.104 --reason "test" 2>&1 | sed 's/^/  /'
sleep 1
chk "client → 外网（应断）" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "fail"
ST=$(ip netns exec box $NG status 2>/dev/null)
echo "$ST" | grep -q "192.168.1.104" && ok "status 能看到断网设备" || bad "status 没列出设备"
echo "$ST" | head -6 | sed 's/^/    /'

echo "== 4. 计数与流量统计"
ip netns exec client ping -c3 -W1 10.9.9.9 >/dev/null 2>&1
ip netns exec box $NG acct 192.168.1.104 >/dev/null 2>&1
ip netns exec client ping -c3 -W1 223.5.5.5 >/dev/null 2>&1 || true
ip netns exec box $NG allow 192.168.1.104 >/dev/null 2>&1
ip netns exec client ping -c3 -W1 10.9.9.9 >/dev/null 2>&1
sleep 1
STATS=$(ip netns exec box $NG stats 2>/dev/null)
echo "$STATS" | head -8 | sed 's/^/    /'
echo "$STATS" | grep -q '"out"' && ok "stats 有收发计数" || bad "stats 为空"

echo "== 5. allow 后立刻恢复"
chk "client → 外网（应恢复）" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "ok"
chk "status 已空" "$(ip netns exec box $NG status 2>/dev/null | grep -c 192.168.1.104)" "0"

echo "== 6. 幂等：再 init 一次不应报错、不应重复规则"
ip netns exec box $NG init --iface e0 >/dev/null 2>&1 && ok "重复 init 不报错" || bad "重复 init 报错"
MASQ=$(ip netns exec box nft list chain inet ng ngpost | grep -c masquerade)
chk "masquerade 只有 1 条" "$MASQ" "1"
MSSN=$(ip netns exec box nft list chain inet ng ngmss | grep -c maxseg)
chk "MSS 只有 1 条" "$MSSN" "1"

echo "== 6b. unacct：删设备时把它的计数规则清掉"
chk "acct 后有 2 条计数规则" "$(ip netns exec box nft list chain inet ng ngacct | grep -c 'acct:192.168.1.104:')" "2"
ip netns exec box $NG unacct 192.168.1.104 >/dev/null 2>&1
chk "unacct 后 0 条" "$(ip netns exec box nft list chain inet ng ngacct | grep -c 'acct:192.168.1.104:')" "0"

echo "== 7. restore：开机恢复（额度过期→断网，窗口内→放行）"
cat > /tmp/rdev.json <<'EOF'
{"devices":[
 {"ip":"192.168.1.104","name":"iPad","quota_min":20,"until":0,"used_min":0,"day":"2026-01-01"},
 {"ip":"192.168.1.105","name":"TV","quota_min":20,"until":9999999999,"used_min":0,"day":"2026-01-01"}
]}
EOF
ip netns exec box $NG restore --devices /tmp/rdev.json >/dev/null 2>&1
chk "过期/未开始的设备被断网" "$(ip netns exec box $NG status | grep -c 192.168.1.104)" "1"
chk "额度窗口内的设备不被断" "$(ip netns exec box $NG status | grep -c 192.168.1.105)" "0"
chk "client 确实上不了网" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "fail"
ip netns exec box $NG restore --devices /tmp/rdev.json >/dev/null 2>&1
chk "restore 幂等（不会重复加规则）" "$(ip netns exec box $NG status | grep -c 192.168.1.104)" "1"
ip netns exec box $NG allow 192.168.1.104 >/dev/null 2>&1


echo "== 8. reset-usage：升级后把今日使用时长清零"
cat > /tmp/rdev3.json <<'EOF'
{"devices":[{"ip":"192.168.1.104","name":"iPad","until":9999999999,"used_min":15,"grant":15,"day":"2026-01-01","sp_used":{"sp0:2026-01-01":5}}]}
EOF
ip netns exec box $NG reset-usage --devices /tmp/rdev3.json >/dev/null 2>&1
chk "used_min/until/grant/sp_used 全清零" "$(python3 -c 'import json;d=json.load(open("/tmp/rdev3.json"))["devices"][0];print(d["used_min"],d["until"],d["grant"],len(d["sp_used"]))')" "0 0 0 0"
chk "设备清单还在" "$(python3 -c 'import json;print(len(json.load(open("/tmp/rdev3.json"))["devices"]))')" "1"

echo
echo "================ 结果：通过 $PASS 项，失败 $FAIL 项 ================"
[ $FAIL -eq 0 ] || exit 1
