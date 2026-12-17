# bin/ 目录说明

本仓库**不随源代码分发 SumatraPDF**（第三方程序，GPL-3.0）。

Slime 入口的 PDF 渲染需要 SumatraPDF 便携版。请自行从官网下载：

- 官网：https://www.sumatrapdfreader.org/download-free-pdf-viewer
- 下载 64 位便携版（portable zip），解压后把 `SumatraPDF.exe` 放到本目录
  （即 `<脚本包>/bin/SumatraPDF.exe`），
  或在脚本配置项 `slime_renderer_path` 里填它的完整路径。

本目录下的 `.exe` 已被 `.gitignore` 忽略，不会被提交。
