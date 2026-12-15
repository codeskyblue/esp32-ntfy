# DEVELOP

面向维护者的实现说明。硬件与用户用法见 `README.md`。

## 约束

- ESP32-C3，MicroPython v1.25.0（ESP-IDF 5.2.2），单核。
- 堆约 128KB 空闲；一次 TLS 握手约需 30~40KB **连续**内存。
- `main.py` 保持精简：源码每增加几 KB 编译产物都会挤占 TLS 所需内存（曾经在 47KB 时必然 ENOMEM）。
- 不要引入 BLE：该固件 BLE + WiFi 同时工作会 Guru Meditation，相关代码已删除。

## 目录

```
config.py   全部可调参数（WIFI 留空 => 首次开机进配网；NTFY_URL 留空 => ntfy.sh；ALERT_TYPE 切马达/蜂鸣器）
main.py     单文件固件逻辑（流、指令、配网、LED/震动输出）
README.md   使用说明
DEVELOP.md  本文件
AGENTS.md   AI 协作约束
```

设备上还会生成 `last_id.txt`（消息游标）和 `settings.json`（网页保存的配置）。

## 运行时结构

单个 `while True` 主循环，无操作系统任务：

```
main()
├─ 启动：软复位残留清理 → AP 首次配网判断 → ensure_servers → 配网线程?（无，单循环）
├─ if AP_STATE.on:            # 配网模式
│    serve_once() + poll_housekeeping()  # 只服务网页，暂停消息流
└─ else:                      # 正常模式
     wifi_connect() → listen()  # 长连接 + 指令
```

### 消息流（listen）

- `urequests.get(topic + "/json?since=<last_id>", stream=True)`，拿到 TLS socket 后 `setblocking(False)`。
- 20ms 轮询 `sock.read(256)`，按 `\n` 切 ndjson；`open` / `keepalive` 忽略。
- 空闲 55s 无数据抛异常 → 主循环指数退避重连；`last_id` 已落盘，消息不丢。
- 看门狗 180s，循环内喂狗；Ctrl-C / 刷机随时可用。

### 指令与回复

- `help/status/test/reboot` 抛 `DeviceCommand`（异常参数必须用位置参数，MicroPython 异常类不支持 kwargs）。
- 异常穿出 `listen` 的 `finally` 关闭流 → 主循环捕获后 `publish_reply()` 发回复 → 重连。
  这样做的原因：C3 上流未关闭时再开第二个 TLS 连接会 ENOMEM。
- 回复带 `esp32-reply` 标签，设备按标签忽略自己的消息，避免循环。

### 配网（AP）

- `ap_start()`：`AP_IF.active(True)` → 配置 SSID/信道（默认 6 信道：1 信道在部分设备上扫不到）→ `ensure_servers()` → **预扫描 WiFi**（此时无客户端，避免翻页时干扰）。
- 网页只绑定 AP 地址 `192.168.4.1:80`；DNS 劫持 0.0.0.0:53，A 记录全解析到板子，AAAA 回空让手机回落到 IPv4。
- 苹果探测路径（`/hotspot-detect.html`）直接回 200 配置页；其他陌生 Host / `/generate_204` 回 302，触发系统弹窗。
- 配置页全静态字符串 + 一小段内联 JS（无外链，省内存）：必填项标记由 JS 维护（空 = 红 `*`，填好 = 绿 `✓`），提交前前端拦一次缺项；自定义 SSID 输入框默认 `hidden disabled`，只有下拉选「自定义 SSID…」才显示并参与提交。
- 保存：`http_respond` → 等 300ms → `ap_stop()` → `WEB["changed"]` → 主循环回正常模式。
- 窗口 300s 到期由 `poll_housekeeping()` 关闭；长按 BOOT 或发 `ap` 消息都能开关，重复触发会续期。

## 内存与稳定性经验

- 监听 socket **永远绑定具体 IP**。绑 `0.0.0.0` 在 AP+STA 共存时响应会走错网卡丢包。
- 每个 HTTP 连接由板子主动 close 会堆 TIME_WAIT，耗尽 lwIP TCP PCB 后 SYN 被丢弃（ping 通、网页打不开）；
  现在的做法是发送后停留 150ms 再关，并复用同一个监听 socket（不随流重连重建）。
- 网页只在配网模式提供，正常模式不监听 80，减少失败面。
- 发送用 `conn.send` + 部分发送重试；`conn.write` 在部分情况下会阻塞。
- 尽量少用异常类、动态分配；GC 在 TLS 连接前、回复前各 collect 一次。

## 部署

```bash
mpremote connect /dev/cu.usbmodem12201 cp config.py main.py :
mpremote connect /dev/cu.usbmodem12201 exec "import machine; machine.reset()"
```

- 这块板子 `mpremote soft-reset` 是空操作（退出码 0 但不复位），必须 `machine.reset()` 或重新上电。
- 执行 `machine.reset()` 后 mpremote 等不到回复会挂住，用 `timeout` 或手动结束即可，板子已重启。
- 串口被占用/卡死时：`pkill -f mpremote`；掉进 ROM 下载模式（`waiting for download`）时：
  `esptool.py --chip esp32c3 --port /dev/cu.usbmodem12201 --after hard_reset run`。

## 测试方法

- **优先从 flash 测试**：`mpremote run main.py` 会把源码字符串一起放进 RAM，内存更紧，容易 ENOMEM。
- 功能验证：发消息后查 `last_id.txt` 是否等于消息 ID（`curl .../json?poll=1&since=...` 取 id）。
- 指令验证：看话题里的 `esp32-reply` 消息标题与内容。
- 配网验证：手机连热点 → `http://192.168.4.1/` → 保存 → `ping 192.168.4.1` 应失败、`sta` 应恢复。
- 串口日志：`mpremote ... repl`；不要手动拨 DTR/RTS。
- 手机自动化（可选）：uiautodev MCP + `adb exec-out screencap -p`。

## 已知限制

- 配网页无鉴权；需要时给 `AP_PASSWORD` 设密码。
- 手机全局 HTTP 代理会导致配置页打不开（现象：ping 通、网页超时）。
- 华为等机型连无互联网热点时会弹“是否继续连接”，需手动确认。
- 配网期间消息流暂停，期间的消息在退出配网后补收。
