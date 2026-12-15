# 默认值文件：设备上的 settings.json > 这里
# WIFI / NTFY_URL 留空 => 首次开机自动进入配网模式，用手机填
WIFI = ""              # 也可预填 "SSID 密码"（或 "SSID/密码"）
NTFY_URL = ""          # 也可预填 "https://ntfy.example.com/your-topic"

# 板载 LED
LED_PIN = 8
LED_ACTIVE_LOW = True   # ESP32-C3 板载 LED 低电平点亮

# 提醒输出：接在 GPIO0（编号 0 的口），负极接地
ALERT_TYPE = "motor"     # "motor"=震动马达（默认） / "buzzer"=有源蜂鸣器
BUZZER_PIN = 0

# 震动马达（ALERT_TYPE="motor"）：起转慢，时间太短几乎没感觉
ALERT_ON_MS = 250        # 单次震动时长
ALERT_OFF_MS = 200       # 两次震动之间的间隔
BOOT_BEEP_MS = 200       # 开机震动时长
MORSE_DOT_MS = 120       # 摩尔斯单位时长

# 有源蜂鸣器（ALERT_TYPE="buzzer"）：响应快，短脉冲也听得清
ALERT_ON_MS_BUZZER = 120
ALERT_OFF_MS_BUZZER = 120
BOOT_BEEP_MS_BUZZER = 80
MORSE_DOT_MS_BUZZER = 70

# 可靠性参数
STREAM_TIMEOUT_S = 55       # 空闲这么久没数据就重连
RECONNECT_MIN_S = 2         # 重连最小间隔
RECONNECT_MAX_S = 60        # 重连最大间隔（指数退避上限）
WDT_TIMEOUT_MS = 180000     # 看门狗
BOOT_BEEP = True            # 开机响一声，确认系统活着

# “电报式”摩尔斯电码：默认只响应 "m 文本" 指令
MORSE_ALERT = False         # True = 每条普通消息也自动敲摩尔斯
MORSE_MAX_CHARS = 12        # 最多播多少个字符，避免响太久
MORSE_FALLBACK_WORD = "MSG" # 中文等无法编码时敲这个词

# 配网模式下的配置页（http://192.168.4.1/）
WEB_ENABLED = True
WEB_PORT = 80

# 上线时把 IP/配置页地址播报到 ntfy 话题
ANNOUNCE_IP = False

# 配置热点：默认关闭，首次使用或长按按键时临时打开
AP_ENABLED = True        # 总开关
AP_SSID = "esp32-ntfy"
AP_PASSWORD = ""         # 空 = 开放网络
AP_CHANNEL = 6           # 热点信道（1 信道在部分设备上扫不到）
CAPTIVE_DNS = True       # 把手机域名解析到板子，自动弹配置页
CONFIG_WINDOW_S = 300    # 配网窗口，5 分钟无操作自动关闭
BUTTON_PIN = 9           # 板载 BOOT 按键（GPIO9，按下为低）
BUTTON_HOLD_MS = 3000    # 长按 3 秒触发
AP_BLINK_MS = 1000       # 配网模式 LED 提示：1 秒闪一次
# 收到这些内容（或标签 esp32-ap）就进入配网模式，方便远程触发
AP_TRIGGER_WORDS = ("ap", "!ap", "config", "配网", "wifi")
