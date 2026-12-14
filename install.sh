#!/usr/bin/env bash
# netguard 一键安装（旁路由 + 上网行为管理）
#   sudo ./install.sh                    # 用当前 DHCP 地址固化，装完即可用
#   sudo ./install.sh --ip 192.168.1.250/24 --gw 192.168.1.1
#   sudo ./install.sh --no-pin           # 只装程序与规则，不动网络配置（地址保持 DHCP）
#   sudo ./install.sh --port 8080 --uninstall
# 幂等：重复执行 = 升级，不会重复写规则/重复建单元。
# 顺序：依赖 → 探测网卡 → 装程序 → 下发规则 → systemd 单元 → 打印结果 → **最后**才固化静态 IP
#       （固化会让网卡重启、SSH 断开，放最后才不至于装到一半掉线）
set -euo pipefail

PREFIX=/opt/netguard
BIN=/usr/local/bin/ngctl
PORT=8080
IP=""; GW=""; IFACE=""; UNINSTALL=0; NOPIN=0

while [ $# -gt 0 ]; do
  case "$1" in
    --ip) IP="$2"; shift 2;;
    --gw) GW="$2"; shift 2;;
    --iface) IFACE="$2"; shift 2;;
    --port) PORT="$2"; shift 2;;
    --no-pin) NOPIN=1; shift;;
    --uninstall) UNINSTALL=1; shift;;
    *) echo "未知参数 $1"; exit 1;;
  esac
done

msg(){ printf "\n\033[1;36m== %s\033[0m\n" "$*"; }
ok(){  printf "  ✅ %s\n" "$*"; }
warn(){ printf "  ⚠️  %s\n" "$*"; }
die(){ printf "  ❌ %s\n" "$*" >&2; exit 1; }

[ "$(id -u)" = "0" ] || die "请用 root 运行：sudo bash install.sh"

# ----------------------------------------------------------------- 卸载
if [ "$UNINSTALL" = "1" ]; then
  msg "卸载"
  systemctl disable --now netguard.service netguard-nft.service 2>/dev/null || true
  rm -f /etc/systemd/system/netguard.service /etc/systemd/system/netguard-nft.service
  nft delete table inet ng 2>/dev/null || true
  rm -rf "$PREFIX"; rm -f "$BIN"
  systemctl daemon-reload
  ok "程序 / 规则 / 服务已删除"

  # 把机器还给原来的样子：撤掉静态地址（回 DHCP）、撤掉 sysctl、恢复默认内核参数
  warn "接下来会改回 DHCP，SSH 可能会断几秒（重连即可）"
  rm -f /etc/netplan/99-netguard.yaml /etc/netplan/99-netguard.yaml.bak /etc/sysctl.d/99-netguard.conf
  sysctl -qw net.ipv4.ip_forward=0 \
             net.ipv4.conf.all.rp_filter=1 net.ipv4.conf.default.rp_filter=1 \
             net.ipv6.conf.all.disable_ipv6=0 net.ipv6.conf.default.disable_ipv6=0 \
             net.ipv6.conf.all.forwarding=0 net.ipv6.conf.default.forwarding=0 2>/dev/null || true
  if command -v nmcli >/dev/null 2>&1; then
    nmcli con delete netplan-eth0 >/dev/null 2>&1 || true
    nmcli -t con show 2>/dev/null | grep -q '^Wired connection 1:' && nmcli con up 'Wired connection 1' >/dev/null 2>&1 || true
  fi
  netplan apply >/dev/null 2>&1 || true
  ok "已恢复：网络回 DHCP、转发关闭、IPv6 打开（系统包 nftables/python3 等保留不删）"
  exit 0
fi

# ----------------------------------------------------------------- 0 环境
msg "0/6 检查环境"
. /etc/os-release 2>/dev/null || true
ARCH=$(uname -m)
case "$ARCH" in aarch64|arm64|x86_64|amd64) ok "架构 $ARCH";; *) die "不支持的架构 $ARCH";; esac
command -v apt-get >/dev/null || die "只支持 Debian/Ubuntu/Armbian（缺 apt-get）"
ok "系统 ${PRETTY_NAME:-unknown}"

msg "1/6 安装依赖"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq || warn "apt update 失败，用已有源继续"
apt-get install -y -qq nftables iproute2 conntrack python3 ca-certificates >/dev/null
for c in nft ip conntrack python3; do command -v $c >/dev/null || die "缺 $c"; done
ok "nft / ip / conntrack / python3 就绪"

# ----------------------------------------------------------------- 2 网卡与地址（只探测）
msg "2/6 网卡与地址（先只探测，最后一步才固化）"
DEF_IF=$(ip -o -4 route show default | awk '{print $5; exit}')
IFACE=${IFACE:-$DEF_IF}
[ -n "$IFACE" ] || die "找不到默认出口网卡，请用 --iface 指定"
CUR_CIDR=$(ip -o -4 addr show dev "$IFACE" | awk '{print $4; exit}')
CUR_GW=$(ip -o -4 route show default | awk '{print $3; exit}')
[ -n "$CUR_CIDR" ] || die "$IFACE 上没有 IPv4 地址（先插网线拿到 DHCP）"
IP=${IP:-$CUR_CIDR}
GW=${GW:-$CUR_GW}
ok "出口网卡 $IFACE · 现值 $CUR_CIDR · 网关 $GW · 将固化为 $IP"
[ "${IP%.*}" = "${GW%.*}" ] || die "网关 $GW 与地址 $IP 不在同一网段（探测到的当前网关是 $CUR_GW），请用 --gw 指定"

pin_ip(){
  local cidr="$1" gw="$2" dev="$3"
  if [ -d /etc/netplan ] && ls /etc/netplan/*.yaml >/dev/null 2>&1; then
    local f=/etc/netplan/99-netguard.yaml
    cat > "$f" <<EOF
network:
  version: 2
  ethernets:
    $dev:
      dhcp4: false
      addresses: [$cidr]
      routes:
        - to: default
          via: $gw
      nameservers:
        addresses: [223.5.5.5, $gw]
EOF
    chmod 600 "$f"
    netplan apply 2>/dev/null || warn "netplan apply 有告警，稍后自检会验证"
    ok "已用 netplan 固化（$f）"
  elif command -v nmcli >/dev/null 2>&1; then
    local con; con=$(nmcli -t -f NAME,DEVICE connection show --active | awk -F: -v d="$dev" '$2==d{print $1;exit}')
    [ -n "$con" ] || die "找不到 $dev 的 NetworkManager 连接"
    nmcli connection modify "$con" ipv4.method manual ipv4.addresses "$cidr" \
      ipv4.gateway "$gw" ipv4.dns "223.5.5.5 $gw" >/dev/null
    nmcli connection up "$con" >/dev/null 2>&1 || warn "nmcli up 失败"
    ok "已用 NetworkManager 固化（$con）"
  else
    warn "既没有 netplan 也没有 NetworkManager：请手动把 $dev 设为静态 $cidr / 网关 $gw"
  fi
}

# （固化动作放在最后一步执行：改地址会让网卡重启、正在跑的 SSH 断开）

# ----------------------------------------------------------------- 3 程序
msg "3/6 安装程序到 $PREFIX"
mkdir -p "$PREFIX"
SRC=$(cd "$(dirname "$0")" && pwd)
for f in ngctl.py ngpanel.py; do
  [ -f "$SRC/$f" ] || die "缺少 $f（请在有 ngctl.py 的目录里运行）"
  install -m 755 "$SRC/$f" "$PREFIX/$f"
done
[ -f "$PREFIX/devices.json" ] || echo '{"devices":[]}' > "$PREFIX/devices.json"
cat > "$BIN" <<EOF
#!/bin/sh
exec /usr/bin/python3 $PREFIX/ngctl.py "\$@"
EOF
chmod 755 "$BIN"
ok "ngctl 已装到 $BIN"

# ----------------------------------------------------------------- 4 规则
msg "4/6 下发转发/ NAT / IPv6 关闭"
python3 "$PREFIX/ngctl.py" init --iface "$IFACE"
python3 "$PREFIX/ngctl.py" verify || warn "自检有未通过项，见上方输出"

cat > /etc/sysctl.d/99-netguard.conf <<'EOF'
net.ipv4.ip_forward=1
net.ipv4.conf.all.rp_filter=2
net.ipv4.conf.default.rp_filter=2
net.ipv6.conf.all.disable_ipv6=1
net.ipv6.conf.default.disable_ipv6=1
net.ipv6.conf.all.forwarding=0
net.ipv6.conf.default.forwarding=0
EOF
sysctl -q --system >/dev/null 2>&1 || true
ok "sysctl 已写入 /etc/sysctl.d/99-netguard.conf"

# ----------------------------------------------------------------- 5 服务
msg "5/6 安装 systemd 单元"
cat > /etc/systemd/system/netguard-nft.service <<EOF
[Unit]
Description=netguard 规则初始化
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/python3 $PREFIX/ngctl.py init --iface $IFACE
ExecStartPost=/usr/bin/python3 $PREFIX/ngctl.py restore --devices $PREFIX/devices.json

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/netguard.service <<EOF
[Unit]
Description=netguard 管理面板
After=network-online.target netguard-nft.service
Requires=netguard-nft.service

[Service]
Type=simple
Environment=NG_PORT=$PORT NG_IFACE=$IFACE NG_DEVICES=$PREFIX/devices.json
ExecStart=/usr/bin/python3 $PREFIX/ngpanel.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
# 先 enable 保证开机自启；restart 让「升级/重装」时新代码立刻生效
# （enable --now 对已经在跑的 unit 是空操作——旧版就是这样导致重装后界面没变）
systemctl enable netguard-nft.service netguard.service >/dev/null 2>&1 || true
systemctl restart netguard-nft.service >/dev/null 2>&1 || true

# 升级/重装后把「今日已用时长 / 倒计时」清零，默认页回到满额度，方便测试。
# 必须趁面板停着做：否则面板 enforcer 手里那份旧内存数据会把刚写的 0 覆盖回去。
systemctl stop netguard.service >/dev/null 2>&1 || true
python3 "$PREFIX/ngctl.py" reset-usage --devices "$PREFIX/devices.json" >/dev/null 2>&1 || true
python3 "$PREFIX/ngctl.py" restore --devices "$PREFIX/devices.json" >/dev/null 2>&1 || true
ok "已重置受管设备的今日使用时长（默认页回到满额度、设备回到断网状态）"

systemctl start netguard.service >/dev/null 2>&1 || true
sleep 1
systemctl is-active netguard.service >/dev/null && ok "netguard.service 运行中" || warn "服务未起来：journalctl -u netguard -n 30"

# ----------------------------------------------------------------- 6 固化 IP + 收尾
# 固化静态 IP 是唯一会让 SSH 断开的一步，所以放在最后：
# 先把地址和后续步骤全部打出来（录屏/操作的人先看到结果），再去改网卡。
msg "6/6 固化静态 IP 并收尾"
BIP=${IP%/*}
cat <<EOF

  ✅ 安装完成

  管理端：   http://$BIP:$PORT/admin      （右上角「管理」也能进）
            默认密码 1234 —— 登录后在页面最下方「修改密码」改掉
  默认页：   http://$BIP:$PORT/          （孩子在这里点「开始上网」）

  接下来（只做一次）：
   1. 到路由器后台，把 $BIP 排除出 DHCP 池（避免把同一个地址分给别人）
   2. 在要管控的设备上「手动设置 IP」：
        网关 = $BIP
        DNS  = $BIP 或 $GW
      （iPad/iPhone：无线局域网 → ⓘ → 配置 IP → 手动）
   3. 打开管理端登记这台设备，然后就能一键断网/放行
   4. 路由器上如有 IPv6 开关，建议关闭（本机已关，但设备仍可能从路由器拿到 v6）

  常用命令：
    ngctl status | ngctl stats | ngctl block <ip> | ngctl allow <ip> | ngctl verify
    systemctl restart netguard        # 重启面板
    sudo bash install.sh --uninstall  # 卸载

EOF

if [ "$NOPIN" = "1" ]; then
  warn "已按 --no-pin 跳过静态 IP 固化（保持 DHCP 地址 $CUR_CIDR）"
  exit 0
fi

printf "\n\033[1;36m== 正在固化静态 IP：%s（本机地址将从 %s 变为它，SSH 会断开几秒）\033[0m\n" "$IP" "$CUR_CIDR"
if [ "$IP" != "$CUR_CIDR" ]; then
  printf "   断开后请重新连接：  ssh root@%s\n" "$BIP"
fi
sleep 2
pin_ip "$IP" "$GW" "$IFACE"
printf "\033[1;36m  已固化为 %s · 若 SSH 断了就重新连： ssh root@%s\033[0m\n" "$IP" "$BIP"
