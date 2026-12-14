# netguard — 家用上网行为管理盒子（旁路由 · 免费分享）

[![ci](https://github.com/jironghui-bit/netguard/actions/workflows/ci.yml/badge.svg)](https://github.com/jironghui-bit/netguard/actions/workflows/ci.yml) [![license: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)

一台 Ubuntu/Debian/Armbian 小主机（ARM 或 x86 均可），一条命令装好，把**要管控的设备**手动设成
「网关指向这台小主机」，就能在手机上看设备、限时、断网、看流量。
不动家里路由器、不影响其它设备；盒子上只做时间与流量管控，**不记录访问内容**。

```
 主路由 192.168.1.1 ──┬── 其它设备（照旧 DHCP，不受影响）
                     │
                ┌────┴─────┐
                │  盒子    │ 192.168.1.250（静态）
                │  nft 转发 │ 网关/DNS 指主路由
                │  面板:8080│
                └────┬─────┘
        iPad 192.168.1.104（手动 IP，网关=盒子）
```

## 安装

```bash
# 方式一：直接从仓库装
git clone https://github.com/jironghui-bit/netguard.git /tmp/netguard
sudo bash /tmp/netguard/install.sh

# 方式二：下载打包好的 tgz（人在国内快一些）
curl -fsSL https://s.laoji.cc/dl/ng.tgz -o /tmp/ng.tgz
tar xzf /tmp/ng.tgz -C /tmp && sudo bash /tmp/netguard-*/install.sh

# 指定地址/端口
sudo bash install.sh --ip 192.168.1.250/24 --gw 192.168.1.1 --port 8080

# 卸载（会把网络改回 DHCP、清掉规则与内核参数）
sudo bash install.sh --uninstall
```

> 新手照着敲的完整步骤（含找 IP、首次登录改密码、录屏要点）：[`docs/install-guide.md`](docs/install-guide.md)

装完会打印两个地址：

| 地址 | 用途 |
|---|---|
| `http://<盒子IP>:8080/` | 默认页（孩子自操作）：大字状态 + 「开始上网」，右上角「管理」 |
| `http://<盒子IP>:8080/admin` | 管理端：设备增删改、断网/放行、看流量、时长限制、改密码 |

## 管理端（要密码）

- **默认密码 `1234`**，登录后请在页面最下方「修改密码」改掉（至少 4 位）。
- 登录状态 12 小时有效（cookie），连续输错 5 次锁 30 秒。
- 能做的事：
  - 设备：登记 / 改名 / 改 IP / 删除；看流量与在线状态
  - 每台设备一行快捷按钮：**开**（放行不限时）· **关**（断网）·
    **10 / 20 / 30 / 60**（放行并倒计时这么多分钟，行内实时显示倒计时）
  - 卡片右上角 **全局开网 / 全局断网**：一次作用于所有受管设备
  - **每天 01:00 全部断网**（时间可改、可关），到点自动执行，每天只执行一次
  - 页面最下方 **流量曲线**：每分钟采样一次，保留 48 小时（更早的自动删除）；
    可切 1h / 2h / 4h / 12h / 24h / 48h，滚轮或 ＋/－ 缩放，拖动平移，双击复位
  - **全局时长限制**：平时（周一–周五）与节假日（周六日 + 自填日期）各设一个分钟数，
    对所有受管设备生效；用完到点自动断网，孩子点「开始上网」按剩余额度放行
  - **特殊时段**（如网课）：按设备单独配，例「周日 20:00–21:00，iPad 上网课，60 分钟」；
    命中时段时用它自己的额度，不占全局额度
- 默认页不用登录（孩子直接点），管理端所有接口都要登录，未登录返回 401。
- 默认页（孩子端）会显示实时倒计时（家长给了 10 分钟就一秒一秒走到 0），
  家长「开」了以后显示「可以用 · 家长已放行（不限时）」。
- **升级/重装会重置今日已用时长**（`reset-usage`，默认页回到满额度），方便测试。

## 用之前只做三件事

1. **路由器后台把盒子 IP 排除出 DHCP 池**（避免同一个地址分给别人）
2. **受管设备手动设 IP**：网关 = 盒子 IP，DNS = 盒子 IP 或主路由
   - iPad/iPhone：无线局域网 → ⓘ → 配置 IP → 手动
   - Android：长按 Wi-Fi → 修改网络 → 高级 → IP 设置=静态
   - Windows：网络属性 → IP 分配=手动
3. **路由器上关掉 IPv6**（本机已关，但设备仍可能从路由器拿到 v6 而绕过管控）

> 想临时完全放开某台设备：把它的「网关」改回主路由即可，一步搞定。

## 命令行

```bash
ngctl status                 # 谁被断了（含丢弃包数）
ngctl block 192.168.1.104    # 断网（同时清理已有连接）
ngctl allow 192.168.1.104    # 放行
ngctl stats                  # 每台设备收发字节
ngctl acct 192.168.1.104     # 给设备加流量计数
ngctl verify                 # 自检：链/规则/转发/IPv6/MSS
```

## 文件

| 文件 | 作用 |
|---|---|
| `install.sh` | 一键安装/升级/卸载（幂等） |
| `ngctl.py` | 规则引擎：建表、断/放、计数、自检（零第三方依赖） |
| `ngpanel.py` | 面板：`/`（孩子）、`/admin`（要密码）、`/api/*`；全局/特殊时段额度 + 到点自动断 |
| `devices.json` | 受管设备清单（面板写入，安装器不覆盖） |
| `tests/` | 容器内自测：`test.sh`（规则集）、`test_ngctl.sh`（引擎）、`test_panel.sh`（HTTP 流程） |

## 已经验证过的

在 Docker（alpine + 4 个 netns 模拟 client/box/router/www）里跑通：

- one-arm 单网口转发 + masquerade ✓
- 按 IP 断网：立即生效、计数器在涨、conntrack 清空 ✓
- 放行后立刻恢复（不用重启服务）✓
- 流量统计（进出字节）✓
- 额度到点自动断（enforcer 轮询）✓
- 面板全流程 72 项 ✓：登录鉴权/默认密码、登记即断网、开始上网按剩余额度、现在结束退款、
  额度用尽拦截、enforcer 到点断、网课时段独立额度、设备改名/改 IP/删除、改密码、退出登录、
  快捷开/关/10/20/30/60 倒计时、全局开/断、每天定时全断、流量采样/曲线接口/48h 清理、默认页倒计时
- 重复 init 幂等（masquerade / MSS 不重复）✓

复跑：

```bash
docker run --rm --privileged -v "$PWD:/t" alpine sh /t/tests/test_ngctl.sh   # 引擎 18 项
docker run --rm --privileged -v "$PWD:/t" alpine sh /t/tests/test_panel.sh    # 面板 72 项
docker run --rm --privileged -v "$PWD:/t" alpine sh /t/tests/test.sh         # 规则集 14 项
```

## 注意（踩过的坑）

- nft 链名别用 `fwd` / `post` / `rt`，是保留字，报 `syntax error, unexpected fwd`。
- `comment` 必须排在 verdict 之后：`... counter drop comment "x"`。
- one-arm 必须 `rp_filter=2`，否则同口进出的回程包被当火星包丢掉。
- 必须做 MSS 钳制（1360），否则部分站点能手握但数据不来。
- 断网必须 `conntrack -D -s <ip>`，否则正在播的视频会继续缓冲几分钟。
- 盒子挂了，受管设备会断网（网关指向它）——这是设计代价，把网关改回主路由即可恢复。

## 许可

AGPL-3.0。仅做时间与流量管控；不抓包、不记录访问网址。
