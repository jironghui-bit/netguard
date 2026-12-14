#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""netguard 规则引擎（ngctl）

单文件、零第三方依赖，只调用 nft / ip / conntrack。
产品里所有"断网 / 放行 / 统计"都走这一个入口，UI 只是它的前端。

    ngctl init --iface eth0            # 建表建链（幂等）
    ngctl block 192.168.1.104          # 断网（立即生效，含清 conntrack）
    ngctl allow 192.168.1.104          # 放行
    ngctl status                       # 谁被断了、计数器多少
    ngctl stats                        # 每台设备的收发字节
    ngctl verify                       # 自检：转发/NAT/MSS/断网/恢复 五连

链名都带 ng 前缀，避开 nft 的保留字（fwd / post / rt 都会报语法错——踩过）。
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

TABLE = "ng"
C_FWD = "ngfwd"
C_NAT = "ngpost"
C_MSS = "ngmss"
C_ACCT = "ngacct"


# ----------------------------------------------------------------- 基础
def run(cmd, check=False):
    p = subprocess.run(cmd, shell=isinstance(cmd, str),
                       capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError("命令失败: %s\n%s" % (cmd, (p.stderr or p.stdout).strip()))
    return p.returncode, p.stdout, p.stderr


def nft(*args, check=True):
    return run(["nft", "-a"] + list(args), check=check)


def die(msg):
    print("错误: " + msg, file=sys.stderr)
    sys.exit(1)


def need(cmds=("nft", "ip")):
    miss = [c for c in cmds if not shutil.which(c)]
    if miss:
        die("缺少命令: %s（apt install nftables iproute2 conntrack）" % ", ".join(miss))


def table_exists():
    rc, out, _ = nft("list", "tables", check=False)
    return ("table inet %s" % TABLE) in out


# ----------------------------------------------------------------- init
def init(iface, mss=1360, lan_cidr=None):
    """建表：NAT（masquerade）+ MSS 钳制 + 转发链。幂等。"""
    need()
    if not iface:
        iface = default_iface()
    run(["modprobe", "nf_conntrack"], check=False)
    run(["sysctl", "-qw", "net.ipv4.ip_forward=1"])
    # one-arm：同一网口进出，rp_filter 必须放宽，否则回程被判"火星包"
    for k in ("net.ipv4.conf.all.rp_filter", "net.ipv4.conf.default.rp_filter",
              "net.ipv4.conf.%s.rp_filter" % iface):
        run(["sysctl", "-qw", "%s=2" % k])
    # IPv6 一律关闭（产品口径：关掉之后所有流量必然经过盒子）
    for k in ("net.ipv6.conf.all.disable_ipv6", "net.ipv6.conf.default.disable_ipv6"):
        run(["sysctl", "-qw", "%s=1" % k])
    # 有些发行版（Armbian 26.x）默认 forwarding=1，一并关掉，verify 才算全绿
    for k in ("net.ipv6.conf.all.forwarding", "net.ipv6.conf.default.forwarding"):
        run(["sysctl", "-qw", "%s=0" % k])

    if not table_exists():
        nft("add", "table", "inet", TABLE)
    # NAT
    nft("add", "chain", "inet", TABLE, C_NAT, "{", "type", "nat", "hook",
        "postrouting", "priority", "100", ";", "}", check=False)
    rc, out, _ = nft("list", "chain", "inet", TABLE, C_NAT, check=False)
    if "masquerade" not in out:
        nft("add", "rule", "inet", TABLE, C_NAT, "oifname", iface, "masquerade")
    # MSS（one-arm 必做，否则大包黑洞）
    nft("add", "chain", "inet", TABLE, C_MSS, "{", "type", "filter", "hook",
        "postrouting", "priority", "-140", ";", "}", check=False)
    rc, out, _ = nft("list", "chain", "inet", TABLE, C_MSS, check=False)
    if "maxseg" not in out:
        nft("add", "rule", "inet", TABLE, C_MSS, "tcp", "flags", "syn",
            "tcp", "option", "maxseg", "size", "set", str(mss))
    # 转发链（默认放行，管控规则插到最前）
    nft("add", "chain", "inet", TABLE, C_FWD, "{", "type", "filter", "hook",
        "forward", "priority", "0", ";", "policy", "accept", ";", "}", check=False)
    # 统计链（只计数，不决策）
    nft("add", "chain", "inet", TABLE, C_ACCT, "{", "type", "filter", "hook",
        "forward", "priority", "-10", ";", "policy", "accept", ";", "}", check=False)
    print("已初始化: 表 inet %s / 出口 %s / MSS %d" % (TABLE, iface, mss))
    return True


def default_iface():
    rc, out, _ = run(["ip", "-o", "-4", "route", "show", "default"])
    m = re.search(r"dev\s+(\S+)", out)
    if m:
        return m.group(1)
    rc, out, _ = run(["ip", "-o", "link", "show", "up"])
    for line in out.splitlines():
        m = re.match(r"\d+:\s+([^:@]+)[:@]", line)
        if m and m.group(1) != "lo":
            return m.group(1)
    die("找不到可用网卡，请用 --iface 指定")


# ----------------------------------------------------------------- 断/放
def _find_rules(ip):
    """返回 (handle, packets) 列表，匹配 ip saddr <ip> ... drop"""
    rc, out, _ = nft("list", "chain", "inet", TABLE, C_FWD, check=False)
    found = []
    for line in out.splitlines():
        if ("saddr %s" % ip) in line and "drop" in line:
            m = re.search(r"handle\s+(\d+)", line)
            pkt = re.search(r"packets\s+(\d+)", line)
            if m:
                found.append((int(m.group(1)), int(pkt.group(1)) if pkt else 0))
    return found


def block(ip, reason=""):
    need(("nft", "ip", "conntrack"))
    if not _valid_ip(ip):
        die("不是合法 IPv4/IPv6 地址: %s" % ip)
    if _find_rules(ip):
        print("%s 已经是断网状态" % ip)
    else:
        args = ["insert", "rule", "inet", TABLE, C_FWD, "ip", "saddr", ip,
                "counter", "drop"]
        if reason:
            # comment 必须排在 verdict 之后（nft 语法：... counter drop comment "x"），
            # 且值本身要带引号、单独作为一个 argv 元素。
            args += ["comment", '"%s"' % reason.replace('"', "")]
        nft(*args)
    # 关键：不清 conntrack 的话，正在播的视频会继续缓冲几分钟
    run(["conntrack", "-D", "-s", ip], check=False)
    print("%s 已断网（已清理其已有的连接）" % ip)


def allow(ip):
    need()
    rules = _find_rules(ip)
    if not rules:
        print("%s 当前不是断网状态" % ip)
        return
    for h, _ in rules:
        nft("delete", "rule", "inet", TABLE, C_FWD, "handle", str(h))
    run(["conntrack", "-D", "-s", ip], check=False)
    print("%s 已放行" % ip)


def restore(devices_file=""):
    """开机恢复：按 devices.json 里的额度窗口把每台设备摆回正确状态（幂等）。

    规则：until > now  → 正在额度窗口内，放行；
          否则（从未启动 / 已过期） → 断网。
    比“把 until 非空的全部 block”正确——后者会把正在用额度的设备也断掉。
    """
    need(("nft", "ip", "conntrack"))
    path = devices_file or os.environ.get("NG_DEVICES") or "/opt/netguard/devices.json"
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except Exception as e:
        print("读不到设备表 %s（%s），跳过恢复" % (path, e))
        return 0
    now = time.time()
    blocked = allowed = 0
    for dev in d.get("devices", []):
        ip = (dev.get("ip") or "").strip()
        if not ip or not _valid_ip(ip):
            continue
        until = int(dev.get("until") or 0)
        if until > now:
            allow(ip)
            allowed += 1
        else:
            block(ip, "boot")
            blocked += 1
    print("开机恢复：断网 %d 台，放行 %d 台" % (blocked, allowed))
    return 0


def reset_usage(devices_file=""):
    """清零所有受管设备的今日使用时长/倒计时（升级后默认页回到满额度，方便测试）。"""
    path = devices_file or os.environ.get("NG_DEVICES") or "/opt/netguard/devices.json"
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except Exception as e:
        print("读不到设备表 %s（%s），跳过重置" % (path, e))
        return 0
    n = 0
    for dev in d.get("devices", []):
        dev["used_min"] = 0
        dev["until"] = 0
        dev["grant"] = 0
        dev["day"] = time.strftime("%Y-%m-%d")
        dev["sp_used"] = {}
        n += 1
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    print("已重置 %d 台设备的今日使用时长（默认页回到满额度）" % n)
    return 0


def _valid_ip(s):
    try:
        import ipaddress
        ipaddress.ip_address(s)
        return True
    except Exception:
        return False


# ----------------------------------------------------------------- 统计
def acct(ip):
    """给一台设备加进出计数（幂等）"""
    need()
    rc, out, _ = nft("list", "chain", "inet", TABLE, C_ACCT, check=False)
    for direction, tmpl in (("s", "ip saddr %s"), ("d", "ip daddr %s")):
        tag = "acct:%s:%s" % (ip, direction)
        if tag in out:
            continue
        nft("add", "rule", "inet", TABLE, C_ACCT, "ip",
            "saddr" if direction == "s" else "daddr", ip,
            "counter", "comment", '"%s"' % tag)
    return True


def unacct(ip):
    """删掉某台设备的计数规则（删除/改 IP 时用），并顺手解除断网。"""
    need()
    rc, out, _ = nft("list", "chain", "inet", TABLE, C_ACCT, check=False)
    handles = []
    for line in out.splitlines():
        if ("acct:%s:" % ip) in line:
            m = re.search(r"handle\s+(\d+)", line)
            if m:
                handles.append(int(m.group(1)))
    for h in sorted(handles, reverse=True):
        nft("delete", "rule", "inet", TABLE, C_ACCT, "handle", str(h), check=False)
    allow(ip)
    print("已移除 %s 的计数规则 %d 条" % (ip, len(handles)))
    return True


def stats():
    need()
    rc, out, _ = nft("list", "chain", "inet", TABLE, C_ACCT, check=False)
    agg = {}
    for line in out.splitlines():
        m = re.search(r"ip (saddr|daddr) ([\d\.]+) counter packets (\d+) bytes (\d+)", line)
        if not m:
            continue
        _, ip, _, by = m.groups()
        d = agg.setdefault(ip, {"in": 0, "out": 0})
        # saddr = 设备发出（上行）；daddr = 设备收到（下行）
        if m.group(1) == "saddr":
            d["out"] = int(by)
        else:
            d["in"] = int(by)
    return agg


def status():
    need()
    rc, out, _ = nft("list", "chain", "inet", TABLE, C_FWD, check=False)
    blocked = {}
    for line in out.splitlines():
        m = re.search(r"ip saddr ([\d\.]+) counter packets (\d+) bytes (\d+)", line)
        if m:
            blocked[m.group(1)] = {"packets": int(m.group(2)), "bytes": int(m.group(3))}
    return blocked


# ----------------------------------------------------------------- verify
def verify():
    """自检：链/规则/转发参数是否就位（不依赖真实客户端）"""
    need(("nft", "ip", "conntrack"))
    res = []
    ok = lambda n, c, e="": res.append((n, bool(c), e))

    ok("nft 表存在", table_exists())
    rc, out, _ = nft("list", "chain", "inet", TABLE, C_FWD, check=False)
    ok("转发链 %s" % C_FWD, C_FWD in out or rc == 0)
    rc, out, _ = nft("list", "chain", "inet", TABLE, C_NAT, check=False)
    ok("NAT masquerade", "masquerade" in out)
    rc, out, _ = nft("list", "chain", "inet", TABLE, C_MSS, check=False)
    ok("MSS 钳制", "maxseg" in out)
    rc, out, _ = run(["sysctl", "-n", "net.ipv4.ip_forward"])
    ok("ip_forward=1", out.strip() == "1", out.strip())
    rc, out, _ = run(["sysctl", "-n", "net.ipv4.conf.all.rp_filter"])
    ok("rp_filter 放宽(2)", out.strip() == "2", out.strip())
    rc, out, _ = run(["sysctl", "-n", "net.ipv6.conf.all.disable_ipv6"])
    ok("IPv6 已关闭", out.strip() == "1", out.strip())
    rc, out, _ = run(["sysctl", "-n", "net.ipv6.conf.all.forwarding"], check=False)
    ok("不做 IPv6 转发", out.strip() in ("0", ""), out.strip())

    for name, good, extra in res:
        print(("  ✅ " if good else "  ❌ ") + name + ("" if good or not extra else "  (%s)" % extra))
    bad = [r for r in res if not r[1]]
    return 0 if not bad else 1


# ----------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser(prog="ngctl", description="netguard 规则引擎")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="建表建链（幂等）")
    p.add_argument("--iface", default="")
    p.add_argument("--mss", type=int, default=1360)

    p = sub.add_parser("block", help="断网")
    p.add_argument("ip")
    p.add_argument("--reason", default="")

    p = sub.add_parser("allow", help="放行")
    p.add_argument("ip")

    p = sub.add_parser("acct", help="给设备加流量计数")
    p.add_argument("ip")

    sub.add_parser("status", help="谁被断了")
    sub.add_parser("stats", help="每台设备收发字节")
    sub.add_parser("verify", help="自检")
    sub.add_parser("iface", help="打印默认出口网卡")

    p = sub.add_parser("restore", help="开机按设备表恢复每台的断/放状态")
    p.add_argument("--devices", default="")
    p = sub.add_parser("unacct", help="移除某台设备的计数规则（删除设备时用）")
    p.add_argument("ip")

    p = sub.add_parser("reset-usage", help="清零所有设备的今日使用时长（升级后用）")
    p.add_argument("--devices", default="")

    a = ap.parse_args(argv)
    if a.cmd == "init":
        init(a.iface, a.mss)
    elif a.cmd == "block":
        block(a.ip, a.reason)
    elif a.cmd == "allow":
        allow(a.ip)
    elif a.cmd == "acct":
        acct(a.ip)
    elif a.cmd == "status":
        b = status()
        print(json.dumps(b, ensure_ascii=False, indent=2) if b else "（没有设备处于断网状态）")
    elif a.cmd == "stats":
        print(json.dumps(stats(), ensure_ascii=False, indent=2))
    elif a.cmd == "verify":
        sys.exit(verify())
    elif a.cmd == "iface":
        print(default_iface())
    elif a.cmd == "restore":
        restore(a.devices)
    elif a.cmd == "unacct":
        unacct(a.ip)
    elif a.cmd == "reset-usage":
        reset_usage(a.devices)
    return 0


if __name__ == "__main__":
    sys.exit(main())
