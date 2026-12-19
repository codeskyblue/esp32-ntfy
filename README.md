# esp32-ntfy

ESP32-C3 + MicroPython 的 ntfy 通知终端：订阅 ntfy 话题，收到消息就闪板载 LED、
震动（蜂鸣器或震动马达）；支持用手机热点配网、消息指令、摩尔斯电码和自定义节奏。

## 功能

- 实时订阅（HTTPS ndjson 长连接，延迟 < 1s），断线自动重连、消息不丢
- 提醒：LED 闪两下 + 振动/蜂鸣两声；支持摩尔斯电码（`m sos`）和自定义长短节奏（`p .-.-.`）
- 手机配网：长按 BOOT 或发 `ap` 消息 → 热点 `esp32-ntfy` → 打开 `192.168.4.1`
- 配网页：协议 / ntfy 主机 / 频道分开填写，WiFi 从扫描结果下拉选择
- 消息指令：`help` `status` `ap` `test` `reboot` `m` `p`（回复为英文）
- 可靠性：消息 ID 落盘、指数退避重连、看门狗、WiFi 填错可重新配网救回

## 硬件

| 部件 | 说明 |
| --- | --- |
| 板载 LED | GPIO8，低电平点亮 |
| 提醒输出 | 震动马达或有源蜂鸣器，正极接 GPIO0，负极接地；`config.py` 里 `ALERT_TYPE = "motor" / "buzzer"` 切换 |
| BOOT 键 | GPIO9，长按 3 秒进入配网 |
| 串口 | `/dev/cu.usbmodem12201`（macOS） |

## 快速开始

1. 刷入 `config.py` 和 `main.py`（默认 WiFi/频道留空，ntfy 服务器默认官方 `ntfy.sh`）
2. 重启后自动进入配网模式，手机完成配置（见下节）

```bash
mpremote connect /dev/cu.usbmodem12201 cp config.py main.py :
mpremote connect /dev/cu.usbmodem12201 exec "import machine; machine.reset()"
```

也可以提前在 `config.py` 里预填 `WIFI = "SSID 密码"` 和 `NTFY_URL`，
这样首次开机直接连网，跳过配网。

## 配网（修改频道 / WiFi）

两种进入方式：**长按 BOOT 键 3 秒**，或往话题发一条 `ap` 消息。配网时 LED 每 1 秒闪一次。
另外，只要还没保存过 WiFi（`settings.json` 和 `config.py` 都没有 SSID），开机就会自动开热点，和是否填了 ntfy 地址无关。

1. 手机连接热点 **esp32-ntfy**（开放网络，可在 `config.py` 设 `AP_PASSWORD`）
2. 浏览器打开 **http://192.168.4.1/**（开 DNS 劫持，多数手机自动弹页）
3. 填写：
   - **协议**：https / http
   - **ntfy 主机**：如 `ntfy.example.com`（不用带协议）
   - **订阅频道**：如 `your-topic`
   - **WiFi**：板子扫描的下拉列表（带信号强度），点“重新扫描”刷新；隐藏网络选「自定义 SSID…」后才会出现输入框
   - **WiFi 密码**：不改留空；点右侧 👁 可临时查看输入内容
4. 保存 → 「已保存」→ 热点立即关闭，板子回到正常工作

带红色 `*` 的是必填项，填好后变成绿色 `✓`；漏填保存时会提示缺哪一项。

5 分钟无操作自动关闭；再长按/再发 `ap` 可提前关闭或续期。
WiFi 填错导致离线时，长按 BOOT 重新配网即可，无需刷机。

## 消息指令

整条消息完全匹配，大小写不敏感；回复为英文（带 `esp32-reply` 标签，设备会忽略自己的回复）。

| 指令 | 作用 |
| --- | --- |
| `help` / `?` / `帮助` | 回复功能帮助 |
| `status` | 回复设备状态（WiFi / IP / 运行时长 / 订阅 / 重连次数） |
| `ap` / `配网` / `wifi` / `config` | 进入配网模式（5 分钟） |
| `test` | 测试提醒（闪灯 + 震动一下） |
| `reboot` | 回复后重启 |
| `m <文本>` | 用摩尔斯电码播放文本，如 `m sos` |
| `p <节奏>` | 自定义节奏：`.`/`短`=滴，`-`/`长`=嗒，如 `p .-.-.`、`p 长短长短长` |
| 其他内容 | 普通提醒（LED 闪两下 + 震动两声） |

发指令时设备会先断开消息流、发回复、再自动重连（约 1~2 秒）。

## 提醒效果

- 普通消息：LED 闪两下 + 震动两声（震动马达默认 250ms 一下、间隔 200ms，见 `ALERT_ON_MS` / `ALERT_OFF_MS`）
- `m <文本>`：摩尔斯电码（震动 + LED 同步），如 `m sos` → `... --- ...`
- `p <节奏>`：自定义长短节奏，空格忽略，最多 40 符号 / 9 秒
- 中文等无法编码的内容敲固定的 `MSG`
- 节奏参数：`MORSE_DOT_MS`（马达 120ms / 蜂鸣器 70ms，随 `ALERT_TYPE` 自动取）、`MORSE_MAX_CHARS`、`MORSE_FALLBACK_WORD`
- `MORSE_ALERT = True` 可让每条普通消息都自动敲摩尔斯（默认关闭）

## 配置项

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `WIFI` | — | `"SSID 密码"`，也可用 `/` 分隔 |
| `NTFY_URL` | 官方 `https://ntfy.sh` | 默认 ntfy 服务器（配网页保存后以设备配置为准） |
| `AP_SSID` / `AP_PASSWORD` | `esp32-ntfy` / 空 | 配网热点 |
| `AP_CHANNEL` | 6 | 热点信道（1 信道在部分设备上扫不到） |
| `CONFIG_WINDOW_S` | 300 | 配网窗口 |
| `BUTTON_PIN` / `BUTTON_HOLD_MS` | 9 / 3000 | 配网按键 |
| `ALERT_TYPE` | `"motor"` | 提醒输出类型：`"motor"` 震动马达 / `"buzzer"` 有源蜂鸣器（时长参数随类型自动切换） |
| `ALERT_ON_MS` / `ALERT_OFF_MS` | 250 / 200 | 单次震动时长 / 间隔（马达起转慢，别调太短） |
| `BOOT_BEEP_MS` | 200 | 开机震动时长 |
| `MORSE_*` | 见上 | 摩尔斯节奏 |
| `STREAM_TIMEOUT_S` | 55 | 空闲重连阈值 |
| `WDT_TIMEOUT_MS` | 180000 | 看门狗 |
| `ANNOUNCE_IP` | False | 上线时把 IP 发到话题 |

设备上的 `settings.json` 保存网页修改的配置，优先级高于 `config.py`。

## 可靠性

- 非阻塞读取，空闲 55s 自动重连；指数退避 2s → 60s
- 连续失败 3 次重启 WiFi 接口；看门狗 180s 兜底
- 消息 ID 持久化：重启/断网不丢消息，恢复后补提醒
- 首次运行回放的历史消息不提醒
- 配网时暂停消息流，保证配置页响应

## 排查

- 串口：`mpremote connect /dev/cu.usbmodem12201 repl`（Ctrl-] 退出）
- 直接读串口不要改 DTR/RTS，某些时序会把 C3 带进 ROM 下载模式；
  卡住用 `esptool.py --chip esp32c3 --port ... --after hard_reset run` 恢复
- 长时间不响：先看 `last_id.txt` 是否更新，再确认 WiFi 与话题地址
- 配置页打不开：手机若有全局代理要先关；连热点提示“无互联网”时选“继续连接”

## 文件

| 文件 | 说明 |
| --- | --- |
| `config.py` | 配置 |
| `main.py` | 主程序（开机自动运行） |
| `README.md` / `DEVELOP.md` / `AGENTS.md` | 使用 / 开发 / AI 协作说明 |
| `integrations/` | AI 工具通知集成（OpenCode 等），安装见 `integrations/README.md` |
| `last_id.txt` | 设备生成，最后处理的消息 ID |
| `settings.json` | 设备生成，网页保存的配置 |
