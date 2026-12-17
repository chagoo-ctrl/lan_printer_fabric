# 第三方组件声明（Third-Party Notices）

本仓库**不分发**任何第三方二进制组件。运行时可选使用的外部程序说明如下。

## SumatraPDF（用户自行下载安装，不随本仓库分发）

- 组件：SumatraPDF 便携版（官网当前版本 3.6.x）
- 用途：Slime 入口的 PDF 渲染器，把 PDF 文档渲染到目标打印机
- 许可证：GNU General Public License v3.0（GPL-3.0）
- 官网/下载：https://www.sumatrapdfreader.org/
- 源代码：https://github.com/sumatrapdfreader/sumatrapdf

本仓库不包含 SumatraPDF 的任何二进制或源码，也未对其进行修改或再分发。
用户需自行从官网下载使用；PrintMesh 与 SumatraPDF 之间仅通过命令行子进程
调用，不构成链接或派生关系。

## 其他运行时依赖

- `pywin32`（导入名 `win32print`）：Python Software Foundation License，运行时依赖，
  由用户通过 pip 安装，本仓库不分发其二进制。
