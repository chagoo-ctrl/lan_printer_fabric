# 参与贡献（Contributing）

PrintMesh（`lan_printer_fabric`）是 Slimel 悬浮球的 `tool` 型脚本，运行在
Windows 办公子网内做 P2P 打印。欢迎通过以下方式参与。

## 报告问题

GitHub Issues，请附上：

- 版本（`status()` 里的 `version`）、Slimel 版本、Windows 版本
- 复现步骤与日志片段（`printmesh.log`、`status()` 的 `last_error`）
- 涉及的打印机型号与 `printLanguage`（如能查到）

## 修改代码的约定

1. **只在 Windows 上做真机验证**：打印路径必须经真实打印验证；Linux 上只能跑逻辑测试
   （`win32print` 缺失时所有公开函数须安全降级，`is_supported()` 返回 False）。
2. **不破坏降级行为**：任何新功能都要考虑非 Windows 环境下的表现。
3. **不鉴权、不加密是明确边界**：本原型假定可信内网，不要把端口暴露公网；
   提交涉及网络路径的改动时请保持这一假设并在文档里注明。
4. **配置项**：新配置项加到 `pyproject.toml` 的 `[tool.slimel.script.settings]`，
   遵守「实际值持久化在 `script_configs/lan_printer_fabric.json`」的既有约定。
5. **测试**：逻辑测试在 Linux/Windows 均可运行；打印相关改动附上真机验证记录。

## 第三方二进制

本仓库**不分发**第三方二进制（如 `SumatraPDF.exe`，GPL-3.0）。请勿把任何第三方
可执行文件提交到仓库（`.gitignore` 已忽略 `bin/*.exe`）。用户自行从官网下载，
说明见 README「SumatraPDF 渲染器」与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 许可

向本仓库提交代码即表示你同意以 [MIT License](LICENSE) 授权你的贡献。
