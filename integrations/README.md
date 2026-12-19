# esp32-ntfy AI 工具集成

把 AI 编程工具的状态通过 ntfy 发给订阅同一话题的 ESP32 通知终端。所有集成共用同一套约定：

| 工具状态 | 发送给 ntfy 的内容 | ESP32 效果 |
| --- | --- | --- |
| 等待用户操作：权限确认、表单/提问 | `m AT` | 摩尔斯电码播放 `AT`（`.- -`） |
| 一次执行结束：成功 / 失败 / 中断 | `m OK` | 摩尔斯电码播放 `OK`（`--- -.-`） |

## 目录结构

```text
integrations/
├── README.md     本文件：统一的安装说明
└── opencode/     OpenCode 插件（已支持）
```

后续计划：

| 工具 | 目录 | 状态 |
| --- | --- | --- |
| OpenCode | `integrations/opencode/` | 已支持 |
| Claude Code | `integrations/claude-code/` | 规划中 |
| Codex | `integrations/codex/` | 规划中 |

Claude Code / Codex 的集成实现后会放到对应目录，并补充到本文档。ESP32 端不需要改动，仍然使用下面的 `ntfyUrl` 和 `topic` 配置。

## 前置条件

1. ESP32 已刷入本仓库固件，并已配网、订阅某个 ntfy 频道。
2. 记住 ESP32 订阅的 **ntfy 服务地址**和**频道名**，安装插件时要用。
3. 所有集成都不需要额外依赖（使用运行时自带的 `fetch`）。

公共配置项（各工具集成通用）：

| 配置 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `ntfyUrl` | 否 | `https://ntfy.sh` | ntfy 服务地址，如自建 `https://ntfy.devsleep.com` |
| `topic` | **是** | — | ESP32 订阅的频道名，每个人的都不一样 |

## OpenCode

适用于 OpenCode 2.x（已在 v2.3.2 验证）。插件源码位于 `integrations/opencode/`，插件 ID 为 `esp32-ntfy`。

### 方式一：复制到 OpenCode 全局插件目录（推荐）

在仓库根目录执行：

```bash
mkdir -p ~/.config/opencode/plugins
cp -R integrations/opencode ~/.config/opencode/plugins/esp32-ntfy
```

然后编辑 `~/.config/opencode/opencode.json`（或 `opencode.jsonc`），在顶层加上 `plugins`（已有则保留其他条目）：

```json
{
  "plugins": [
    {
      "package": "./plugins/esp32-ntfy",
      "options": {
        "ntfyUrl": "https://ntfy.sh",
        "topic": "your-topic"
      }
    }
  ]
}
```

- `topic` **必填**，填 ESP32 订阅的频道名。
- `ntfyUrl` 可选，默认 `https://ntfy.sh`；自建 ntfy 就填自己的地址。
- `package` 的相对路径相对于 `opencode.json` 所在目录，所以全局配置里就是 `./plugins/esp32-ntfy`；也可以写绝对路径。

如果希望仓库改动直接生效，可以用软链接代替复制：

```bash
ln -s "$(pwd)/integrations/opencode" ~/.config/opencode/plugins/esp32-ntfy
```

（目标 `~/.config/opencode/plugins/esp32-ntfy` 需尚不存在。）

### 方式二：直接引用仓库目录（不复制）

在 `~/.config/opencode/opencode.json` 里把 `package` 指向仓库中 `integrations/opencode` 的绝对路径：

```json
{
  "plugins": [
    {
      "package": "/path/to/esp32-ntfy/integrations/opencode",
      "options": {
        "ntfyUrl": "https://ntfy.devsleep.com",
        "topic": "eesp32"
      }
    }
  ]
}
```

### 环境变量（可选）

不想把地址/频道写进配置时，可用环境变量提供：

- `ESP32_NTFY_URL`：ntfy 服务地址，默认 `https://ntfy.sh`
- `ESP32_NTFY_TOPIC`：频道名

### 验证

保存配置后 OpenCode 会自动加载插件；也可以执行：

```bash
opencode plugin list
```

列表里应出现 `esp32-ntfy`。之后：

- 让 OpenCode 弹出权限确认或提问 → ESP32 应震动/蜂鸣摩尔斯 `AT`
- 完成一次回复 → ESP32 应震动/蜂鸣摩尔斯 `OK`

若未生效，检查：`topic` 是否与 ESP32 当前订阅频道一致、`package` 路径是否是包含 `index.js` 的目录、OpenCode 服务日志里是否有 `[esp32-ntfy]` 开头的提示。

### 卸载

从 `opencode.json` 的 `plugins` 中删除对应条目；如果用了方式一，再删除 `~/.config/opencode/plugins/esp32-ntfy` 目录。

## Claude Code

规划中，尚未提供安装包。实现后会在 `integrations/claude-code/` 提供，并在此补充安装步骤。

## Codex

规划中，尚未提供安装包。实现后会在 `integrations/codex/` 提供，并在此补充安装步骤。
