#!/bin/bash
# 在容器里验证 one-arm 旁路由 + 按 IP 断网 的核心规则集（不碰宿主机网络）
# 拓扑：client(192.168.1.104) --- br-lan --- box(192.168.1.250) --- br-lan --- router(192.168.1.1) --- www(10.9.9.9)
set -u
PASS=0; FAIL=0
ok(){ echo "  ✅ $1"; PASS=$((PASS+1)); }
bad(){ echo "  ❌ $1"; FAIL=$((FAIL+1)); }
chk(){ if [ "$2" = "$3" ]; then ok "$1 ($2)"; else bad "$1 (期望 $3，实际 $2)"; fi; }

echo "== 0. 依赖"
if command -v apk >/dev/null; then
  # 先用官方源；在国内拉不动就自动换阿里云镜像重试
  apk add --no-cache iproute2 nftables iputils conntrack-tools >/dev/null 2>&1 || {
    sed -i "s#dl-cdn.alpinelinux.org#mirrors.aliyun.com#g" /etc/apk/repositories
    apk add --no-cache iproute2 nftables iputils conntrack-tools >/dev/null 2>&1
  }
else
  apt-get update -qq >/dev/null 2>&1
  apt-get install -y -qq iproute2 nftables iputils-ping conntrack >/dev/null 2>&1
fi
for c in ip nft ping conntrack; do command -v $c >/dev/null && ok "$c 就绪" || bad "$c 缺失"; done

echo "== 1. 造拓扑（4 个 netns + 一个网桥）"
for n in br-lan router box client www; do ip netns del $n 2>/dev/null; ip link del $n 2>/dev/null; done
ip link add br-lan type bridge && ip link set br-lan up
ip netns add router; ip netns add box; ip netns add client; ip netns add www

mkveth(){ # name_a, ns_a, ip_a, name_b, ns_b, ip_b
  ip link add $1 netns $2 type veth peer name $4 netns $5
  ip netns exec $2 ip addr add $3 dev $1
  ip netns exec $2 ip link set $1 up
  ip netns exec $5 ip addr add $6 dev $4
  ip netns exec $5 ip link set $4 up
  # 把两端挂到同一个网桥（ns 内网卡无法直接挂宿主网桥，改用 host 侧 veth 中转）
}
# 用 3 对 veth：每对一端在 ns，另一端留在宿主并挂 br-lan
pair(){ # ns, nsif, nsip, hostif
  ip link add $4 type veth peer name $2 netns $1
  ip link set $4 master br-lan && ip link set $4 up
  ip netns exec $1 ip link set lo up
  ip netns exec $1 ip addr add $3 dev $2
  ip netns exec $1 ip link set $2 up
}
pair router r0 192.168.1.1/24 hr
pair box    e0 192.168.1.250/24 hb
pair client c0 192.168.1.104/24 hc
# 模拟外网
ip link add wr type veth peer name w0 netns www
ip link set wr netns router && ip netns exec router ip addr add 10.9.9.1/24 dev wr
ip netns exec router ip link set wr up
ip netns exec www ip link set lo up
ip netns exec www ip addr add 10.9.9.9/24 dev w0 && ip netns exec www ip link set w0 up
ok "拓扑建立完成"

echo "== 2. box：转发 + NAT + MSS 钳制（产品里就是这套）"
ip netns exec box sysctl -qw net.ipv4.ip_forward=1
ip netns exec box sysctl -qw net.ipv6.conf.all.disable_ipv6=1
ip netns exec box ip route add default via 192.168.1.1
ip netns exec box nft add table inet ng
ip netns exec box nft 'add chain inet ng ngpost { type nat hook postrouting priority 100 ; }'
ip netns exec box nft 'add rule inet ng ngpost oifname "e0" masquerade'
ip netns exec box nft 'add chain inet ng ngmss { type filter hook postrouting priority -140 ; }'
ip netns exec box nft 'add rule inet ng ngmss tcp flags syn tcp option maxseg size set 1360'
ip netns exec box nft 'add chain inet ng ngfwd { type filter hook forward priority 0 ; policy accept ; }'
# router 侧也要 NAT 才能出到 www
ip netns exec router sysctl -qw net.ipv4.ip_forward=1
ip netns exec router nft add table ip rtrnat
ip netns exec router nft 'add chain ip rtrnat rpost { type nat hook postrouting priority 100 ; }'
ip netns exec router nft 'add rule ip rtrnat rpost oifname "wr" masquerade'
ip netns exec client ip route add default via 192.168.1.250
ok "规则下发完成"

echo "== 3. 放行状态：受管设备能上网（经过 box）"
chk "client → 外网 ping" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "ok"
echo "  box 上 conntrack 条目: $(ip netns exec box conntrack -L 2>/dev/null | wc -l)"

echo "== 4. 断网状态：按 IP drop + 清 conntrack"
ip netns exec box nft 'add rule inet ng ngfwd ip saddr 192.168.1.104 counter drop'
ip netns exec box conntrack -D -s 192.168.1.104 >/dev/null 2>&1
chk "client → 外网 ping（应失败）" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "fail"
CNT=$(ip netns exec box nft -a list chain inet ng ngfwd | grep -c 'saddr 192.168.1.104')
chk "drop 规则存在" "$CNT" "1"
PKT=$(ip netns exec box nft -a list chain inet ng ngfwd | awk '/saddr 192.168.1.104/{for(i=1;i<=NF;i++) if($i=="packets"){print $(i+1);exit}}')
if [ "${PKT:-0}" -gt 0 ]; then ok "drop 计数器在涨 (packets=$PKT)"; else bad "drop 计数器为 0"; fi
chk "conntrack 已清空" "$(ip netns exec box conntrack -L 2>/dev/null | grep -c 192.168.1.104)" "0"

echo "== 5. 恢复：删规则后立刻恢复（不需要重启服务）"
H=$(ip netns exec box nft -a list chain inet ng ngfwd | awk '/saddr 192.168.1.104/{for(i=1;i<=NF;i++) if($i=="handle"){print $(i+1);exit}}')
ip netns exec box nft delete rule inet ng ngfwd handle $H
chk "client → 外网 ping（应恢复）" "$(ip netns exec client ping -c2 -W2 10.9.9.9 >/dev/null 2>&1 && echo ok || echo fail)" "ok"

echo "== 6. IPv6 关闭的效果"
ip netns exec box ip -6 addr show 2>/dev/null | grep -c 'scope global' | xargs -I{} sh -c 'if [ {} -eq 0 ]; then echo "  ✅ box 无全局 IPv6"; else echo "  ❌ box 仍有 {} 个全局 IPv6"; fi'
chk "box 的 IPv6 forwarding=0" "$(ip netns exec box cat /proc/sys/net/ipv6/conf/all/disable_ipv6)" "1"

echo "== 7. MSS 钳制规则在（防止大包黑洞）"
chk "MSS 规则条数" "$(ip netns exec box nft list chain inet ng ngmss | grep -c maxseg)" "1"

echo
echo "================ 结果：通过 $PASS 项，失败 $FAIL 项 ================"
[ $FAIL -eq 0 ] || exit 1
