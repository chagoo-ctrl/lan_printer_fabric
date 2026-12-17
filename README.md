# PrintMesh — 局域网对等打印网格（`lan_printer_fabric`）

一组运行在 Windows 办公子网内的 **P2P 打印节点**：没有中心服务器，节点之间自动发现、
互相同步打印机清单，并把已渲染好的打印数据（RAW）送到目标机器的本地打印后台或
9100 语义中继端口。本脚本是 Slimel 悬浮球的 `tool` 型脚本（`get_menu` / `on_action`
任务子页面）。

## 1. 它能做什么 / 不能做什么

**能做**

- 自动发现同子网节点（UDP 有限广播），并通过标准库 HTTP 做 Gossip 同步，最终各节点
  看到一致的全网打印机清单。
- 三条打印路径：
  - **Slime 代理（1.12）**：可主动安装（非管理员自动 UAC 提权）固定的 `Slime` 队列，
    经环回入口（38410）固定走 PDF 渲染；离线节点也可绑定，上线即可用，支持本地与跨节点。
  - **M5 面向脚本/程序**：`POST /job` 直接把设备 RAW 提交到目标机的本地 spooler。
  - **M6 面向系统/普通程序**：每台打印机开一个 9100 语义 RAW 中继，可在客户端
    挂载为“标准 TCP/IP 打印机”，普通 Windows 程序无需改造即可打印。
- 透传已渲染的 RAW 数据：ZPL、ESC-POS、PCL、PostScript、纯文本。

**不能做（明确边界）**

- Slime 入口只搬运 PDF 中性文档，设备相关渲染由目标节点的 SumatraPDF + 厂商驱动完成；
  裸 `POST /job` 仍只接受已渲染的设备 RAW，不接受通用文档。
- 原型**不做鉴权、不加密**，假定运行在可信内网；请不要把端口暴露到公网。
- 不替代打印驱动：目标机仍需安装对应打印机的厂商驱动。

## 2. 运行环境与安装

- 操作系统：Windows 10 / 11。
- **Python 3.13**（`requires-python >= 3.13`）。
- 唯一第三方依赖：**pywin32（导入名 `win32print`，建议 >= 307）**，其余全部标准库。
  在非 Windows 环境下 `win32print` 优雅降级（`is_supported()` 返回 False，
  公开函数安全返回），便于在 Linux 上做逻辑测试。
- PDF 渲染另需外部程序 **SumatraPDF**：**不随本仓库分发**，请自行从官网下载，见下文「SumatraPDF 渲染器」。

安装步骤：

1. 把整个 `lan_printer_fabric/` 目录放入 Slimel 的 `scripts/` 目录
   （目录名建议与脚本 id 一致）。
2. 启动 Slimel，右键「脚本 → 刷新脚本列表」。若提示缺依赖，按悬浮球引导自动安装
   pywin32；也可手动：
   ```
   py -3.13 -m pip install "pywin32>=307"
   ```
3. Slimel 0.1.30+ 会读取 `pyproject.toml` 的 `[tool.slimel.script.autostart]`，
   主程序启动 2 秒后自动「启动服务」；不需要时到「设置 → 开机自启动」取消勾选
   「局域网对等打印代理」。也可随时进入本脚本任务子页手动「▶ 启动服务」。

### 防火墙

服务端口 **58723**（UDP 发现 + TCP HTTP 共用），中继默认从 **38400** 起按槽位分配。
以管理员身份运行 PowerShell 执行：

```powershell
New-NetFirewallRule -DisplayName 'PrintMesh Discovery UDP' -Direction Inbound -Action Allow -Protocol UDP -LocalPort 58723
New-NetFirewallRule -DisplayName 'PrintMesh HTTP TCP'      -Direction Inbound -Action Allow -Protocol TCP -LocalPort 58723
New-NetFirewallRule -DisplayName 'PrintMesh Relay TCP'     -Direction Inbound -Action Allow -Protocol TCP -LocalPort 38400-38420
```

旧系统没有 `NetSecurity` 模块时，用 netsh 回退：

```
netsh advfirewall firewall add rule name="PrintMesh Discovery UDP" dir=in action=allow protocol=UDP localport=58723
netsh advfirewall firewall add rule name="PrintMesh HTTP TCP"      dir=in action=allow protocol=TCP localport=58723
netsh advfirewall firewall add rule name="PrintMesh Relay TCP"     dir=in action=allow protocol=TCP localport=38400-38420
```

### SumatraPDF 渲染器（自行下载，不随仓库分发）

Slime 入口的 PDF 渲染依赖外部程序 **SumatraPDF**（GPL-3.0，第三方）。本仓库**不附带**
`SumatraPDF.exe`，请自行从官网下载 64 位便携版：

- 下载：<https://www.sumatrapdfreader.org/download-free-pdf-viewer>（portable zip）
- 解压后把 `SumatraPDF.exe` 放到 `<脚本包>/bin/SumatraPDF.exe`，或在配置项
  `slime_renderer_path` 填写它的完整路径。
- 找不到渲染器时 `status()` 的 `renderer_ok=false`、`last_error="renderer_missing"`，
  作业明确失败，不会静默回退 RAW。

## 2.1 Slime 代理打印机（1.12：主动安装 + 离线可绑定 + 固定 PDF 渲染）

系统里只有一个固定的 `Slime` 队列（Microsoft Print to PDF 驱动），应用打印到它
统一产出 PDF，入口固定走 PDF 渲染，不再提供 RAW 透传开关：

```
应用 -> Slime 队列(Print to PDF) -> SlimePort(127.0.0.1:38410) -> SlimeIngress(PDF)
   ├─ local: -> 本节点 SumatraPDF 渲染到目标打印机
   └─ node:  -> 对端 /document -> 该节点 SumatraPDF 渲染（全机型可打）
```

渲染器缺失时作业明确失败并在 `status()` 返回 `renderer_ok=false`、
`last_error="renderer_missing"`，不会静默回退 RAW。

主动安装：菜单「安装/修复 Slime 虚拟打印机」幂等检测——已存在跳过；
管理员直接创建；**非管理员自动弹 UAC 提权**创建。服务启动时也会自动检测，缺
Slime 且非管理员只在日志提示、不阻断启动。手动安装（管理员，PowerShell）作为回退：

```powershell
Add-PrinterPort -Name SlimePort -PrinterHostAddress 127.0.0.1 -PortNumber 38410
Add-Printer -Name Slime -DriverName "Microsoft Print To PDF" -PortName SlimePort
```

配置（推荐用菜单「绑定 Slime 目标打印机」）：

- `slime_ingress_port`：入口端口，默认 38410。
- `slime_target`：
  - 空 / `default`：跟随系统默认；若默认是 Slime 自身则回退到第一台物理非 Slime。
  - `local:<打印机名>`：本节点指定打印机。
  - `node:<节点ID>/<打印机名>`：跨节点，**离线节点也可绑定**；节点上线后直接
    打印即可，无需重新绑定（绑定列表含离线节点，状态标注在线/离线）。
- `slime_renderer_path`：`SumatraPDF.exe` 路径；留空用 `<脚本包>/bin/SumatraPDF.exe`（需自行下载放入，见上文）。
- `slime_queue_name`：代理队列名，默认 `Slime`，用于回环护栏。
- `slime_port_name`：环回端口对象名，默认 `SlimePort`。

> 注意：Slime 不会被中继管理器再建中继、也不对外发布；节点目标不能是本机，
> 固定渲染路径也保留“入口→自身”回环护栏。

## 3. 常用操作（任务子页）

- **启动/停止服务**：装配或关闭全部后台组件。
- **刷新本机打印机**：重新枚举本地打印机，清单变化时自动递增版本号。
- **查看在线节点 / 全网打印机**：在线表只含拿到直接证据的节点；全网清单含本机
  与所有在线节点的打印机（标注 local/remote 与中继端口）。
- **发送测试打印**：先选打印机序号，再选 `text` 或 `zpl`，提交前会再次校验序号边界。
- **查看作业日志**：本机 in/out 作业记录，最多保留最新 200 条。

> 1.12 已移除「切换 Slime 透传/渲染」「手动添加节点 IP」「安装远程打印机」
> 「卸载 PrintMesh 打印机」「自检与诊断」五个入口。远程打印机如需系统挂载，
> 请直接用 Windows「添加打印机」按对端中继端口创建，或继续使用 `POST /job`。

## 4. 手动 IP 兜底（仅旧配置兼容）

1.12 不再提供「手动添加节点 IP」菜单，也不再写入 `manual_ips`。旧配置中的
`manual_ips` 仍会在启动时只读探测一次，并与路由快照中的 known 地址一起工作；
1.13 将移除该兼容路径。UDP 广播在跨 VLAN、广播被交换机抑制或客户端隔离
（AP isolation）时可能无法互见，建议改用可路由网段或静态 DNS/网关方案。

## 5. 演练模式 dry_run

把配置 `dry_run` 设为 `true` 后，中继与 `/job` **只落盘不真正打印**：

- 数据写入系统临时目录下的 `printmesh_dry_run/`（每个文件 `.raw`），
  用于核对内容与流程。
- 启动时自动清理上次残留，目录内文件数量封顶 50，超出删除最旧文件，避免堆积。
- 演练结束把 `dry_run` 改回 `false` 并重启服务即可。

## 6. 排查“疑似重复 node_id”

每台节点首次运行会生成并持久化自己的 `node_id`。如果直接复制了整份配置，多台机器
会共用同一 `node_id`。系统在 60 秒窗口内检测到同一 `node_id` 的源 IP 变化达到
2 次，即标记“疑似重复 node_id”并告警。

- 通过 `status()` 的 `last_error` 或日志 `printmesh.log` 查看被标记的 id。
- 处理：删除克隆机配置中的 `node_id`（或清空其配置文件），重启服务让其重新生成
  唯一身份。

## 7. 排查“提交成功但打印机不动作”（v4 驱动不支持 RAW）

现象：日志显示 `RAW 提交成功`，队列不报错、不卡作业，但物理打印机完全没反应；
高频观察队列可见作业状态 `Spooling → Printing → Printing, Retained`，随后被清除。

根因：Windows 可能把该打印队列默认绑定为 **v4 的 Microsoft IPP Class Driver**
（数据格式 PWG-Raster）。v4 驱动不支持传统 RAW 数据直通，`WritePrinter` 字节被
spooler 接受，驱动却无法消费，于是作业被静默丢弃。注意这与 PrintMesh 代码无关——
连记事本/GDI 打印同样不会出纸。

处理（把队列切回支持 RAW 的 v3 厂商驱动）：

```powershell
# 方式一：PowerShell（管理员）
Set-Printer -Name "Deli M2500ADW" -DriverName "Deli M2500ADW"
# 方式二：打印机属性 → 高级 → 驱动程序，选择同名 v3 厂商驱动
```

切换后重新打印即可出纸。1.12 已移除「自检与诊断」入口；排障请查看
`status()` 的 `last_error`、`/info` 与 `printmesh.log`，必要时用
`printer_win.list_printers_raw_capability()` 在脚本控制台检查驱动能力。

### 7.1 打印语言用错：EPL 机型发了 ZPL

v3 驱动模型**不等于**“能消费任意 RAW 文本”。即使切到 v3，仍要确认设备实际支持
的打印语言。打印机注册表 `DsDriver\printLanguage` 给出了该信息：

```powershell
# 查看某台打印机声明的打印语言（EPL / ZPL / PCL…）
Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Control\Print\Printers\POSTEK G-3106\DsDriver" |
  Select-Object printLanguage
```

现场实测 POSTEK G-3106 的 `printLanguage={EPL}`，即它是 **EPL 机型**；若发 ZPL
语法（`^XA…^XZ`）设备不识别、不动作。改用 EPL2 指令（`N/q/Q/A/P`）后成功打印。
`make_test_page('epl')` 已提供 EPL 测试页，`make_test_page('zpl')` 用于 ZPL 机型。

### 7.2 GDI/主机基打印机：无直通语言，自动走 GDI 文本后端

若 `printLanguage` 为空（如 Deli M2500ADW），该设备是纯 GDI/主机基打印机（基于
UNIDRV），不声明任何可直通页面语言，RAW 文本/PCL 都不会被直接消费；但 GDI 路径
（如 `Out-Printer`、记事本）正常出纸。

**自 1.3 起**，统一提交入口会自动识别这类设备：当 `printLanguage` 为空时，不再走
RAW 透传，而是调用 GDI 文本后端（`submit_gdi_text_print_job`），通过打印机 DC 在
服务端本地渲染文本（支持 UTF-8/GBK、多行、自动分页）。因此客户端无需安装对应厂商
驱动，网络仅经 PrintMesh 的 TCP/IP 中继，不依赖 SMB。GDI 后端面向文本类作业；
标签指令（EPL/ZPL/TSPL）仍由对应标签机经 RAW 透传处理。

> 若需要在客户端用完整驱动渲染复杂版式，可手工把对端中继挂载为系统打印机，
> 让客户端 GDI 打印、spooler 传输渲染后的页面数据（该路径同样不依赖 SMB）。

## 8. 卸载

- 卸载单台远程打印机：1.12 起请用 Windows「打印机和扫描仪」删除对应
  `PrintMesh_` 端口/打印机；脚本不再提供菜单入口。
- 停用本脚本：先「停止服务」，再从 `scripts/` 移除目录即可。卸载默认保留
  `script_configs/lan_printer_fabric.json` 以便重装恢复，需要彻底清理时手动删除。

## 9. 配置持久化注意（已知坑）

`pyproject.toml` 里的 `default` 只是出厂默认值；脚本一旦运行，实际值按 **key**
持久化在 `script_configs/lan_printer_fabric.json`，用户在该 JSON 里的值优先于
`pyproject` 默认值。修改配置后请刷新脚本列表（或重启服务）。1.12 起用
`status()` 查看运行态，不再提供自检菜单。

## 10. 模块一览

| 文件 | 职责 |
|------|------|
| `protocol.py` | 常量、JSON 编解码、身份初始化、本机 IP 探测（含 bind_iface） |
| `printer_win.py` | win32 降级探测、打印机枚举、RAW 提交、并发信号量与分块、测试页、驱动版本与 RAW 能力检测 |
| `fabric.py` | 双容器、UDP/HTTP/维护/中继组件、监督自愈、作业跟踪、门面 |
| `printer_install.py` | 远程打印机挂载/卸载、防火墙命令、提权检测、printui/netsh 回退 |
| `__init__.py` | Slimel 菜单渲染与动作分发 |

## 11. 许可

本项目代码以 [MIT License](LICENSE) 开源。本仓库不附带第三方二进制；运行时使用的
SumatraPDF（GPL-3.0）需用户自行从官网下载安装，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
欢迎按 [CONTRIBUTING.md](CONTRIBUTING.md) 参与贡献。
