# 更新日志（Changelog）

> 注：自仓库公开起，`SumatraPDF.exe` 不再随仓库分发（需自行下载，见 README）；以下历史条目中「包内自带」等表述为旧版本记录。


## [1.12] — 2026-12-10

### 新增（Added）

- `status()`：只读状态快照，字段 `running/version/node_id/node_name/http_port/
  ingress_port/relay_ports/active_jobs/print_busy/renderer_ok/last_error`。
  服务未初始化时也不创建 `PrintFabric`、不读写配置。
- `document_render.renderer_available(cfg=None)`：包内 SumatraPDF 与自定义路径共用
  同一可用性判断；`status()`、打印前预检与发布门禁复用。
- `PrintFabric.ports_released()`：停止后探测 HTTP/入口/中继端口是否释放。

### 变更（Changed）

- **Slime ingress 固定 PDF 渲染**：删除 `slime_passthrough` 配置、菜单动作和路由
  分支；本地目标始终 `render_pdf_to_printer`，跨节点始终 `/document`。渲染器缺失时
  明确报 `renderer_missing`，禁止静默回退 RAW。
- **菜单 14 → 9 项**：删除切换透传/渲染、手动添加节点 IP、安装远程打印机、
  卸载 PrintMesh 打印机、自检与诊断；保留启动/停止、刷新打印机、在线节点、
  全网打印机、安装 Slime、绑定/查看绑定、测试打印、查看日志。
- **自启动子页 3 → 2 项**：只保留服务状态（只读）和重启服务。
- `stop()` 可重复调用；停止时统一关闭中继/入口/HTTP 并等待组件退出，超时或端口
  未释放写入 `last_error`。
- `manual_ips` 仅保留后端只读探测兼容，1.12 不再写入该配置，1.13 移除。
- `requires_slimel` 提升为 `>=0.1.33`；版本三处同步为 `1.12`。

### 删除（Removed）

- `_action_toggle_passthrough`、`_action_add_manual_ip`、`_action_install_printer`、
  `_action_uninstall_printer`、`_action_self_check`、`_action_diag` 及对应导入。
  `printer_install` 模块仍保留，供 `install_slime`/防火墙逻辑使用。

### 验证

- `test_lan_printer_fabric.py` 16 项：版本/菜单、status 只读、active_jobs、
  renderer_ok、stop 幂等、真实启停端口释放、中继端口快照、固定渲染、跨节点路由、
  manual_ips 兼容。
- 包根检查通过：只有 `lan_printer_fabric/`，含 `bin/SumatraPDF.exe`，无缓存/日志/配置。

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/) 规范，版本号采用 `主版本.次版本` 形式；全部版本归档于飞书云盘 `lan_printer_fabric_versions` 目录，代码内版本号与本文件保持同步。

## [1.11] — 2026-12-09

### 修复（Fixed）——Slimel 0.1.31 自启动审查配套

- **启动失败回滚**：`PrintFabric._start_locked()` 拆为 `_start_components()` + 外层
  `try/except`；`_spawn()` 在部分组件已启动后抛异常时，先置 `_stop_event`，再由
  `_cleanup_components(1.0)` 关闭/回收已创建组件，避免孤儿线程。
- **停止统一 deadline**：`_cleanup_components(timeout)` 对所有组件共用一个
  `time.monotonic()` deadline 逐个 `join(remaining)`，不再每个组件各等 2 秒
  （最坏 5×2 秒）；`_stop_locked()` 调用后置 `_running=False`。
- **只读/停止入口不再创建对象**：`get_autostart_menu()` 直接读 `_FABRIC`，未启动时
  显示“已停止”；`_action_stop()` 在 `_FABRIC is None` 时直接返回，不新建
  `PrintFabric`、不读配置。Slimel 每次刷新脚本都会调用 stop，避免从未启动也产生
  副作用。

### 兼容（Compatibility）

- 需 Slimel >= 0.1.31 以获得可取消定时器、`on_done` 完成回调与
  `skip_no_stop` 刷新保护；Slimel 0.1.30 仍可加载本版本，但旧宿主无法完全避免
  自启动 stop 的并发/退出残留问题。
- 版本号升至 1.11，接口与配置不变；归档至飞书云盘 `lan_printer_fabric_versions`。

## [1.10] — 2026-12-08

### 新增（Added）——随 Slimel 主程序自启动

- `pyproject.toml` 新增 `[tool.slimel.script.autostart]`：
  `enabled = true`、`action = "start"`、`stop_action = "stop"`、`delay = 2.0`。
  Slimel 主程序启动 2 秒后在动作线程池调用既有 `on_action(ctx, "start")`，
  退出时（配置允许）调用 `stop`，无需脚本改启动逻辑。
- 新增可选的自启子页：`get_autostart_menu(ctx)` 提供服务状态（只读）、重启服务、
  自检与诊断；`on_autostart_action(ctx, action_id)` 在动作线程执行。
  入口在 Slimel「设置 → 开机自启动 → 本脚本 · 自启菜单」。

### 兼容（Compatibility）

- `autostart` 表需要 **Slimel >= 0.1.30**；旧宿主会忽略该表，脚本仍可手动启动，
  不影响既有功能。

### 修复（Fixed）

- `PrintFabric.start/stop` 增加生命周期锁：自启动可能在启动动作尚未结束时
  请求停止（刷新脚本列表/退出），旧实现会因 `_running` 仍为 `False` 直接返回，
  留下监听线程；现在停止会等待启动收尾后再执行。

### 验证

- 在 Slimel 0.1.30 离屏集成中验证：主程序启动后自动拉起服务、菜单勾选状态
  持久化、本次启动不落盘、退出时调用 `stop`；脚本自身菜单/动作回归不变。

## [1.9] — 2026-12-08

### 修复（Fixed）——Slime 入口端口被中继抢占导致映射整体失效

- **根因**：`RawRelayManager` 的端口分配从不预留 Slime 入口端口（`slime_ingress_port`，
  默认 38410）。当某台打印机的 sticky 中继映射落在 38410（历史版本 11 台打印机时
  产生并被持久化），中继先于入口绑定该端口；叠加监听 socket 的 `SO_REUSEADDR`，
  Windows 允许入口“假绑定”成功而不报错，连接却被先绑定的中继全部抢走，Slime 绑定
  的本地/节点目标永远不被调用（作业被误投到占用端口的那台虚拟打印机）。
- 新增 `_ingress_port()` 与 `_evict_ingress_collision()`：reconcile 开始即自愈，
  停掉并清除任何占用入口保留端口的中继，使其随后在空闲端口重建。
- `_start_on_free_port()` 的 sticky 复用与空闲扫描两条路径都**显式跳过入口保留端口**，
  从分配层面杜绝再次撞车；打印机数量超过入口端口偏移量时也不会再误占。

### 变更（Changed）

- 监听 socket（`RelayListener`，含 `SlimeIngressListener`）**不再设置 `SO_REUSEADDR`**，
  恢复 Windows 独占绑定：端口冲突时直接硬报错（WSAEADDRINUSE）并由预留/自愈逻辑避让，
  不再出现“服务健康但 Slime 静默失效”的旁路。

### 验证

- 新增端口预留/自愈自测，覆盖：入口端口被占用时 reconcile 自动迁出、sticky 与空闲
  扫描均不分配保留端口、无冲突时正常分配、迁移后目标在新端口重建；连同既有
  路由两模式、自动安装、提权绑定自测全部通过。

## [1.8] — 2026-12-08

### 新增（Added）——主动安装 + 任意节点（含离线）绑定

- 新增菜单「安装/修复 Slime 虚拟打印机」与 `printer_install.ensure_slime_with_elevation`：
  已存在幂等跳过；管理员直接创建；**非管理员自动写提权脚本并经 UAC 拉起管理员
  PowerShell**（`Start-Process -Verb RunAs`），结束后复检，用户取消或失败均如实返回。
- 新增 `all_bindable_printers()`：聚合本机 + 在线(live) + 离线(known) 全部打印机，
  带 `online` 标记并按 node_id 去重（在线优先）。**离线节点的打印机也能绑定**，
  绑定串持久化；节点上线后直接打印即可，无需重新绑定。
- 维护循环在节点超时剔除时把其记录转入 known，保留打印机清单；新增
  `bind_slime_printer()` / `slime_binding_status()` 门面，绑定状态可显示在线/离线。

### 变更（Changed）

- `ensure_slime_queue` / `ensure_slime_with_elevation` 的管理员判定改为可注入并惰性
  解析，避免默认参数在定义期绑定导致的测试替身失效。

### 验证

- 新增自测 12 条（提权 6 + 绑定 6），连同自动安装 6 条、路由两模式 20 条全部通过。

## [1.7] — 2026-11-17

### 新增（Added）——Slime 虚拟队列启动时自动安装

- 新增 `printer_install.ensure_slime_queue()`：服务启动时幂等检测，**在没有 Slime
  虚拟打印机的机器上自动创建** `SlimePort`（标准 TCP/IP，127.0.0.1:38410）与
  `Slime` 队列（Microsoft Print to PDF 驱动），经该端口直接映射到入口程序；
  已存在则整体跳过，不重复创建。
- 新增 `build_ensure_slime_commands()`：命令带存在性守卫，可重复执行；`fabric.start()`
  在枚举/reconcile 之前调用，使新队列被正确识别并排除中继。新增配置项 `slime_port_name`。
- `printer_win` 新增 `list_ports()` / `port_exists()`。

### 边界（明确）

- 自动创建系统打印对象需要管理员权限：非管理员进程不强制创建，只在日志给出
  “以管理员身份运行一次”的提示，不阻断服务其余功能。

### 验证

- 新增自动安装自测 6 条（命令生成、已存在跳过、缺失+管理员创建、缺端口补齐、
  非管理员拒绝、执行失败上抛），连同路由两模式自测全部通过。

## [1.6] — 2026-11-17

### 新增（Added）——Slime 纯透传模式（默认）

- 新增配置项 `slime_passthrough`（默认 **true**）：入口不做任何处理或能力预检，
  把字节作为 RAW 直接透传——本地目标走 `submit_raw_print_job`，节点目标走
  `submit_remote_job`（对端 `/job`）；能打与否由目标设备自身决定。
- 菜单新增「**切换 Slime 透传/渲染**」；门面新增 `set_slime_passthrough` /
  `slime_passthrough`。
- 设为 `false` 时回到 1.5 的 PDF 渲染路径（本地 SumatraPDF、节点 `/document`），
  两条路径并存、可随时切换，回环护栏在两种模式下都生效。

### 边界（明确）

- 纯透传不保证目标能解析：GDI/主机基打印机（如 Deli，printLanguage 空）不消费
  外部 RAW，标签机只认各自 PDL；需要“全机型可打”时切回 PDF 渲染模式。

### 验证

- 路由逻辑自测扩为两模式共 20 条断言全绿。

## [1.5] — 2026-11-17

### 变更（Changed）——Slime 改为 PDF 中性代理，支持任意机型与跨节点

- Slime 固定队列的驱动由设备专用驱动改为 **Microsoft Print To PDF**：应用打印到 Slime 后统一产出**中性格式 PDF**（经环回 TCP/IP 端口送达入口），与具体设备解耦；队列本身固定，不随目标切换驱动。
- 设备相关的渲染下沉到**目标打印机所在节点**：新增 `document_render` 模块，调用随包 `bin/SumatraPDF.exe` 无界面把 PDF 渲染到该节点已安装的打印机（本地目标本机渲染、节点目标对端渲染）。

### 新增（Added）

- 新增 HTTP 端点 **`POST /document`**：接收中性 PDF 并渲染到本机指定打印机；与只透传设备 RAW 的 `POST /job` 区分。
- `route_ingress` 支持 **`node:<节点ID>/<打印机名>`** 跨节点路由：把 PDF 转发到目标节点的 `/document`；新增 `_parse_target`、`_submit_remote_document`，并保留回环护栏（节点目标不能是本机、本地目标不能是 Slime 自身）。
- 菜单新增「绑定 Slime 目标打印机」「查看 Slime 当前绑定」：可在本机与在线节点的全部打印机中选择并持久化（`slime_target`）；新增配置项 `slime_renderer_path`。

### 验证

- 路由逻辑自测 12 条全绿（本地/节点分流、自身节点与显式 Slime 拒绝、畸形规格、缺打印机、默认机为 Slime 的回退）。
- 现场验证中性格式获取（Print to PDF 经本地文件端口与 TCP/IP 端口均产出 `%PDF`）与 SumatraPDF 无界面渲染链路；物理出纸以打印机旁确认为准。

## [1.4] — 2026-11-16

### 新增（Added）

- 新增 **Slime 代理打印机**：系统打印机列表（控制面板 / Win11 设置）中出现名为 `Slime` 的本地队列，普通应用（Word、PDF 阅读器等）可直接打印，完整保留版式，无需手动转文本。
- 新增 **Slime 入口监听** `SlimeIngressListener`（默认端口 38410）：复用中继的连接/收包/EOF 作业边界逻辑，把“提交固定打印机”替换为路由回调；入口数据是客户端已用目标机驱动渲染好的 RAW，按 RAW 直投，不经过 GDI 文本后端。
- 新增**路由层** `PrintFabric.route_ingress()` 与配置项 `slime_ingress_port`、`slime_target`、`slime_queue_name`：支持 `local:default`（默认机）、`local:<打印机名>`（显式指定）；`node:` 跨节点路由为后续版本。
- 新增 `shared_local_printers()`：返回可共享/建中继的真实打印机，**排除 Slime 代理队列自身**；中继 reconcile、对外发布与全网聚合均改用该列表，并在 reconcile 中清理失效的 relay_map 条目。

### 修复（Fixes）——回环防护（现场实测两类死循环，均已根治）

- **默认机漂移回环**：Win10“让 Windows 管理默认打印机”及 Word 切换 `ActivePrinter` 会把系统默认改成 Slime，导致入口按“默认”路由到自身、无限递归。已固定默认打印机模式，并让默认解析在目标为 Slime/缺失时回退到第一台物理非 Slime 打印机（`_fallback_printer`，优先 USB/LPT/IP 端口）。
- **Slime 被误建中继**：Slime 队列本身是本地打印机，曾被中继管理器枚举并在 38410 建中继，与入口抢端口并经 GDI 文本后端反复放大数据。已将 Slime 从中继枚举中排除，并加显式回环护栏（目标等于代理队列名即拒绝）。

### 验证（现场实测）

- GDI 富文档（标题/中英文多段落/分隔线/矩形，14581 字节）与真实 Word 文档（test.docx，1325 字节）分别打印到 Slime，均经 38410 路由到 Deli M2500ADW、RAW 提交成功，单次连接、无回环、队列即时清零，全程不依赖 SMB、客户端无需另装驱动。

## [1.3] — 2026-11-13

### 新增（Added）

- 新增 **GDI 文本后端**：`printer_win.submit_gdi_text_print_job()` 通过打印机 DC（`win32ui.CreateDC` + `TextOut`）在服务端本地渲染文本，专为不声明任何直通页面语言的 GDI/主机基打印机（如 Deli M2500ADW）设计。支持多编码解码（UTF-8/GBK/latin-1）、多行、按可打印区域自动分页、固定页边距与 12pt 宋体，复用全局打印信号量与每打印机锁。
- 统一提交入口 `PrintFabric.submit_print()` 改为**按设备能力自动分流**：注册表 `printLanguage` 为空的 GDI 打印机走 GDI 文本后端；声明 EPL/ZPL/PCL 等语言的设备继续走 RAW 字节透传。客户端无需安装对应厂商驱动，网络仅经 PrintMesh 的 TCP/IP 中继，不依赖 SMB。
- 新增 `gdi_backend_supported()`、`_decode_text()`；`win32ui`/`win32con` 采用与 `win32print` 一致的优雅降级，缺失时 GDI 后端自动不可用并回退 RAW。

### 验证（现场实测）

- 在 Deli M2500ADW 上完成全链路验证：经 TCP 连接中继端口 38401 发送多行文本（105 字节），中继 EOF 触发提交，自动分流到 GDI 后端并成功出纸，全程不使用 SMB、不要求客户端安装 Deli 驱动。
- 说明能力边界：GDI 后端面向**文本类**作业；标签指令（EPL/ZPL/TSPL）仍由对应标签机经 RAW 透传消费，不经过 GDI 文本渲染。

## [1.2] — 2026-11-13

### 新增（Added）

- 自检与诊断增加“本机打印机驱动 RAW 能力”检测：通过 `EnumPrinterDrivers` 读取驱动主版本（v3/v4），逐台标注是否支持 RAW 直通；当**物理打印机（USB/IP/WSD/LPT 等端口）被绑定 v4 驱动**时，自动写入问题清单并提示切换为 v3 厂商驱动。虚拟打印机（Print to PDF / XPS / OneNote 等）的 v4 驱动不会误报。
- 新增**打印语言检测**：`printer_win.get_printer_languages()` 读取注册表 `DsDriver\printLanguage`，逐台给出设备可识别的页面语言（如 EPL/ZPL/PCL）；`list_printers_raw_capability()` 结果增加 `languages` 字段。对**物理端口但无任何直通语言的 GDI/主机基打印机**，自检明确提示“RAW 不可用，需走系统挂载”并写入问题清单。
- `make_test_page()` 新增 `epl` 测试页（EPL2 指令 `N/q/Q/A/P`），与原 `text`、`zpl` 并列；选用哪种应与目标打印机声明的打印语言一致。
- `printer_win` 新增 `get_driver_versions()`、`get_printer_languages()`、`list_printers_raw_capability()`，全部沿用优雅降级：非 Windows / 缺 pywin32 时返回空，不抛异常。

### 部署排错（现场环境侧根因，已实测确认）

- **v4 驱动根因**：Windows 可能把打印队列默认绑定为 **v4 的 Microsoft IPP Class Driver**（PWG-Raster），该驱动不支持 RAW 数据直通，`WritePrinter` 字节被 spooler 接受但驱动无法消费，作业状态 `Spooling → Printing → Printing, Retained` 后被静默清除。解决：`Set-Printer -Name "<队列>" -DriverName "<v3 厂商驱动>"`，或在打印机属性「高级」里改用 v3 驱动。
- **打印语言用错根因（关键）**：v3 驱动模型不等于“能消费任意 RAW 文本”。现场实测 POSTEK G-3106 的 `printLanguage={EPL}`，即它是 **EPL 机型**，此前一直发 ZPL 语法（`^XA…^XZ`）设备不识别；改用 EPL2 指令后标签成功打印。
- **GDI 主机基机型**：Deli M2500ADW 的 `printLanguage` 为空，属纯 GDI/主机基打印机（UNIDRV），不声明任何可直通页面语言，RAW 文本/PCL 均不被消费（GDI 路径 `Out-Printer` 正常出纸）。这类打印机的正确远程方式是「安装远程打印机」系统挂载，而非 RAW 直通。

## [1.1] — 2026-11-13

### 修复（Fixes）

- 修复 `show_nodes` 动作执行异常：`PrintFabric` 门面缺失 `online_nodes()` 方法导致 `AttributeError`，已补齐该方法（内部返回 `live.all_nodes()`），并核对入口调用的全部 15 个门面方法，无同类隐患。
- 修复部分驱动 / pywin32 下 `StartDocPrinter` 报 `ValueError: This information level is not supported`：`DOC_INFO` 由 level 2 改为兼容性最好的 **level 1**，三元组 `(文档名, 输出文件, "RAW")`。

### 新增（Added）

- 文件日志系统：模块加载即启用，`RotatingFileHandler` 单文件 2MB、保留 3 个备份、UTF-8，落盘 `%LOCALAPPDATA%\PrintMesh\printmesh.log`（无该环境变量时回退 `%TEMP%\PrintMesh\printmesh.log`）。
- 动作异常的完整 Traceback 写入日志文件，同时保留宿主原有异常弹窗行为。
- 自检与诊断页面第一行显示日志文件完整路径。
- 补全中继与 `/job` 作业的成功 / 失败日志（来源 IP、字节数、提交打印机、结果），消除此前成功路径无任何日志的盲区。

### 部署排错（环境因素，非代码缺陷）

- 现场出现“测试打印提交成功但物理打印机不动作”：根因为队列被 Windows 默认绑定 **v4 Microsoft IPP Class Driver**，不支持 RAW 直通，作业 `Printing, Retained` 后静默丢弃；切换到 v3 厂商驱动后出纸。该问题的自动检测能力在 1.2 实现，详见 [1.2] 条目。

## [1.0] — 初始原型（Initial Prototype）

### 功能（Added）

- L1 成员层：UDP 有限广播发现 + 标准库 HTTP Gossip，无中心 P2P 架构。
- L2 打印层：`win32print` RAW 提交 + 9100 语义 RAW 中继（每打印机独立监听端口）。
- 核心组件：`LiveTable`（含重复 node_id 检测）、`KnownAddresses`、`UdpDiscovery`、`HttpApiServer`、`MaintenanceLoop`、`JobTracker`、`RelayListener` / `RawRelayManager`、监督退避自愈。
- 透传已渲染的 ZPL / ESC-POS / PCL / PostScript / 纯文本 RAW；不渲染 PDF / Word，原型不含鉴权与加密。
- `printer_install`：远程打印机挂载 / 卸载、防火墙命令生成（覆盖 58723 与中继段 38400-38420）。
- 28 项逻辑护栏测试（GT-01 ~ GT-90）全部通过，测试用替身不依赖真实网络 / win32 / 提权。

### 已知问题（Known Issues，已在 1.1 修复）

- `PrintFabric` 门面缺失 `online_nodes()` 方法。
- `StartDocPrinter` 使用 level 2，在部分驱动上不被支持。
