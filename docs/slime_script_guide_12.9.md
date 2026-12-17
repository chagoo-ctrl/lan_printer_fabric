# 从 slime SCRIPT_GUIDE 迁出的 lan_printer_fabric 示例（原 §12.9）

slime 公开前把具体业务脚本示例从 SCRIPT_GUIDE 移除，此示例归档到本仓库。
接口本身（`[tool.slimel.script.autostart]` 复用任务动作）仍以 slime 的
SCRIPT_GUIDE §12 为准；示例中的脚本即本仓库。

### 12.9 完整例子 A：复用任务动作（`lan_printer_fabric` 1.10 的做法）

```toml
[tool.slimel.script]
id = "lan_printer_fabric"
name = "局域网对等打印代理"
type = "tool"

[tool.slimel.script.autostart]
enabled = true
action = "start"
stop_action = "stop"
delay = 2.0
```

脚本无需改启动逻辑——它本来就有：

```python
def get_menu(ctx):
    return [{"id": "start", "label": "▶ 启动服务"}, ...]

def on_action(ctx, action_id):
    if action_id == "start":
        fabric.start()
    elif action_id == "stop":
        fabric.stop()
```

