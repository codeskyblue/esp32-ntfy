# 订阅 ntfy 话题，收到消息闪灯 + 蜂鸣；配网模式提供手机配置页。
# 设计：非阻塞读流、空闲重连、消息 ID 落盘、看门狗兜底。
import gc
import os
import time

import machine
import network
import urequests
import ujson
import usocket
from machine import Pin, PWM, WDT

import config

LAST_ID_FILE = "last_id.txt"
SETTINGS_FILE = "settings.json"

CONNECT_TIMEOUT_S = 6       # DNS + TCP + TLS + 响应头超时
STREAM_IDLE_MS = getattr(config, "STREAM_TIMEOUT_S", 55) * 1000   # 长连接空闲这么久没数据就重连（keepalive 约 45s）
READ_CHUNK = 256
LOOP_SLEEP_MS = 20
LIVE_SKIP_MS = 5000          # 首次运行：回放的历史消息不提醒
ALERT_DEBOUNCE_MS = 1500     # 1.5 秒内多条消息只响一次
STABLE_SESSION_S = 30        # 连接活过这么久就重置退避计数
EAGAIN_ERRNOS = (11, 110, 116)  # EAGAIN / ETIMEDOUT
ID_CHARS = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-_"
TOPIC_CHARS = ID_CHARS + ".~"
CAPTIVE_PATHS = ("/generate_204", "/gen_204", "/hotspot-detect.html",
                 "/library/test/success.html", "/ncsi.txt", "/connecttest.txt",
                 "/redirect", "/success.txt", "/canonical.html")

STATUS = {
    "last_msg": "",
    "last_msg_ticks": None,
    "reconnects": 0,
    "last_error": "",
    "announced_ip": None,
}




class BadSinceError(Exception):
    pass


class DeviceCommand(Exception):
    """需要发回复/重启的指令：先关掉消息流腾出内存，再由主循环处理"""

    def __init__(self, text, title, reboot=False):
        self.text = text
        self.title = title
        self.reboot = reboot


led_pin = Pin(config.LED_PIN, Pin.OUT, value=1 if config.LED_ACTIVE_LOW else 0)
buzzer_pin = Pin(config.BUZZER_PIN, Pin.OUT, value=0)
ALERT_TYPE = getattr(config, "ALERT_TYPE", "motor")
IS_MOTOR = ALERT_TYPE != "buzzer"   # 震动马达 / 有源蜂鸣器共用同一 GPIO
if not IS_MOTOR and getattr(config, "BUZZER_PASSIVE", False):
    # 只有无源蜂鸣器才需要 PWM 发声；马达和有源蜂鸣器直接给电平
    buzzer_pwm = PWM(buzzer_pin, freq=2300, duty_u16=0)
else:
    buzzer_pwm = None

try:
    button = Pin(getattr(config, "BUTTON_PIN", 9), Pin.IN, Pin.PULL_UP)
except Exception:
    button = None


# ---------- LED / 震动 / 蜂鸣 ----------

def led(on):
    """板载 LED 开关（兼容低电平点亮）"""
    if config.LED_ACTIVE_LOW:
        led_pin.value(0 if on else 1)
    else:
        led_pin.value(1 if on else 0)


def buzz(on):
    """提醒输出开关：马达/有源蜂鸣器给电平，无源蜂鸣器走 PWM"""
    if buzzer_pwm:
        buzzer_pwm.duty_u16(32768 if on else 0)
    else:
        buzzer_pin.value(1 if on else 0)


def beep(ms):
    """LED 和马达/蜂鸣器同步动 ms 毫秒"""
    led(1)
    buzz(1)
    time.sleep_ms(ms)
    led(0)
    buzz(0)


def _cfg(name, motor_v, buzzer_v):
    """按 ALERT_TYPE 取参数：先取 config 里对应的 *_BUZZER 后备值，再退到内置默认"""
    if not IS_MOTOR:
        b = getattr(config, name + "_BUZZER", buzzer_v)
        if b != getattr(config, name, motor_v):
            return b
    return getattr(config, name, motor_v)


ALERT_ON_MS = _cfg("ALERT_ON_MS", 250, 120)
ALERT_OFF_MS = _cfg("ALERT_OFF_MS", 200, 120)
BOOT_BEEP_MS = _cfg("BOOT_BEEP_MS", 200, 80)
MORSE_DOT_MS = _cfg("MORSE_DOT_MS", 120, 70)


def alert(times=2, on_ms=None, off_ms=None):
    """收到消息：闪灯 + 震动/蜂鸣，默认两下。时长按 ALERT_TYPE 取默认"""
    on_ms = ALERT_ON_MS if on_ms is None else on_ms
    off_ms = ALERT_OFF_MS if off_ms is None else off_ms
    for _ in range(times):
        beep(on_ms)
        time.sleep_ms(off_ms)


def alert_safe(*args, **kwargs):
    """提醒失败也不能影响主循环"""
    try:
        alert(*args, **kwargs)
    except Exception as e:
        print("alert error:", e)
        try:
            led(0)
            buzz(0)
        except Exception:
            pass


# ---------- 设置读写 ----------

def load_settings():
    try:
        d = ujson.loads(open(SETTINGS_FILE).read())
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_settings(d):
    try:
        text = ujson.dumps(d)
    except Exception:
        return False
    try:
        with open(SETTINGS_FILE, "w") as f:
            f.write(text)
        return True
    except OSError as e:
        print("save settings err:", e)
        return False


def valid_topic(t):
    if not t or len(t) > 64:
        return False
    for c in t:
        if c not in TOPIC_CHARS:
            return False
    return True


def current_url():
    scheme, host, topic = url_parts()
    if host and topic:
        return "%s://%s/%s" % (scheme, host, topic)
    return config.NTFY_URL.rstrip("/")


def config_wifi():
    """只解析 config.py 里的 WIFI"""
    raw = config.WIFI.strip()
    for sep in ("/", "\n", "\t"):
        if sep in raw:
            a, b = raw.split(sep, 1)
            return a.strip(), b.strip()
    parts = raw.split(None, 1)
    if len(parts) != 2:
        return None, None
    return parts[0], parts[1].strip()


def wifi_credentials():
    """优先 settings.json，其次 config.WIFI"""
    saved = load_settings()
    if saved.get("ssid"):
        return saved["ssid"], saved.get("password", "")
    ssid, pwd = config_wifi()
    if not ssid:
        raise ValueError("config.WIFI 格式应为：SSID 密码")
    return ssid, pwd


# ---------- WiFi ----------

def wifi_ssid_now():
    try:
        return network.WLAN(network.STA_IF).config("essid")
    except Exception:
        return ""


def wifi_connect(wdt=None, timeout_s=30):
    ssid, password = wifi_credentials()
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    if wlan.isconnected():
        if wifi_ssid_now() == ssid:
            return wlan
        print("WiFi switching to", ssid)
        wlan.disconnect()
        time.sleep(1)
    print("WiFi connecting to", ssid, "...")
    try:
        wlan.config(pm=network.WLAN.PM_NONE)  # 关省电，降低延迟
    except Exception:
        pass
    wlan.connect(ssid, password)
    deadline = time.ticks_add(time.ticks_ms(), timeout_s * 1000)
    while not wlan.isconnected():
        if wdt:
            wdt.feed()
        poll_housekeeping()
        if time.ticks_diff(deadline, time.ticks_ms()) < 0:
            raise OSError("WiFi connect timeout")
        time.sleep(0.5)
    print("WiFi ok:", wlan.ifconfig()[0])
    return wlan


def wifi_reset():
    """连续失败后重启 WiFi 接口，解决 DHCP/关联卡死"""
    print("resetting WiFi interface")
    try:
        wlan = network.WLAN(network.STA_IF)
        wlan.disconnect()
        wlan.active(False)
        time.sleep(1)
        wlan.active(True)
    except Exception as e:
        print("wifi reset err:", e)


# ---------- 消息 ID 持久化 ----------

def valid_id(mid):
    if not mid or len(mid) > 64:
        return False
    for c in mid:
        if c not in ID_CHARS:
            return False
    return True


def load_last_id():
    try:
        mid = open(LAST_ID_FILE).read().strip()
    except OSError:
        return None
    return mid if valid_id(mid) else None


def save_last_id(mid):
    try:
        with open(LAST_ID_FILE, "w") as f:
            f.write(mid)
    except OSError as e:
        print("save id err:", e)


# ---------- 消息处理 ----------

HELP_TEXT = (
    "Available commands (send the exact word as a message):\n"
    "help / ?            show this help\n"
    "status              device status (WiFi, IP, uptime, topic, reconnects)\n"
    "ap / config / wifi  enter setup mode: hotspot esp32-ntfy, 5 min\n"
    "test                test alert (LED flash + one beep)\n"
    "reboot              reboot the device\n"
    "m <text>            play <text> as Morse code (e.g. m sos)\n"
    "p <pattern>         play a custom beat (e.g. p .-.-. or p 长短长短长)\n"
    "anything else       normal alert (2 beeps)\n"
    "\n"
    "Note: the message stream pauses in setup mode. "
    "Long-press the BOOT button for 3s also enters setup mode."
)


def publish_reply(text, title="ESP32"):
    """把回复发到当前话题（带 esp32-reply 标签，自己会忽略）"""
    for attempt in (0, 1, 2, 3):
        gc.collect()
        time.sleep_ms(150)
        r = None
        try:
            r = urequests.post(current_url(), data=text.encode(),
                               headers={"X-Title": title, "X-Tags": "esp32-reply"},
                               timeout=8)
            code = r.status_code
            try:
                r.close()
            except Exception:
                pass
            print("reply sent:", title, code)
            return True
        except Exception as e:
            print("reply err", attempt, e)
            time.sleep_ms(500)
    return False


def fmt_age(ticks_ref):
    """距离 ticks_ref 多久（用于 status 回复）"""
    if ticks_ref is None:
        return "no message yet"
    age = time.ticks_diff(time.ticks_ms(), ticks_ref) // 1000
    if age < 5:
        return "just now"
    if age < 60:
        return "%ds ago" % age
    if age < 3600:
        return "%d min ago" % (age // 60)
    return "%d h ago" % (age // 3600)


def status_data():
    wlan = network.WLAN(network.STA_IF)
    last = STATUS["last_msg_ticks"]
    return {
        "url": current_url(),
        "ssid": wifi_ssid_now() or "-",
        "ip": wlan.ifconfig()[0] if wlan.isconnected() else "",
        "uptime_s": time.ticks_ms() // 1000,
        "last_msg": STATUS["last_msg"],
        "last_msg_age_s": (time.ticks_diff(time.ticks_ms(), last) // 1000
                           if last is not None else None),
        "last_id": load_last_id(),
        "reconnects": STATUS["reconnects"],
        "last_error": STATUS["last_error"],
    }


def status_text():
    d = status_data()
    return ("ESP32 online\nWiFi: %s\nIP: %s\nUptime: %d min\n"
            "Topic: %s\nReconnects: %d\nLast message: %s"
            % (d["ssid"], d["ip"] or "not connected", d["uptime_s"] // 60,
               d["url"], d["reconnects"],
               fmt_age(STATUS["last_msg_ticks"])))


MORSE_CODE = {
    "A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.",
    "G": "--.", "H": "....", "I": "..", "J": ".---", "K": "-.-", "L": ".-..",
    "M": "--", "N": "-.", "O": "---", "P": ".--.", "Q": "--.-", "R": ".-.",
    "S": "...", "T": "-", "U": "..-", "V": "...-", "W": ".--", "X": "-..-",
    "Y": "-.--", "Z": "--..",
    "0": "-----", "1": ".----", "2": "..---", "3": "...--", "4": "....-",
    "5": ".....", "6": "-....", "7": "--...", "8": "---..", "9": "----.",
}


def play_morse(text):
    """用蜂鸣器 + LED 把消息敲成摩尔斯电码；返回是否播过"""
    dot = MORSE_DOT_MS
    max_chars = getattr(config, "MORSE_MAX_CHARS", 12)
    budget = time.ticks_add(time.ticks_ms(), 9000)
    start = time.ticks_ms()
    played = 0
    src = (text or "").upper()
    if not any(c in MORSE_CODE for c in src):
        # 中文等无法编码的内容：敲一个固定的 MSG，保证仍是电报声
        src = getattr(config, "MORSE_FALLBACK_WORD", "MSG")
    for ch in src:
        if time.ticks_diff(budget, time.ticks_ms()) <= 0:
            break
        if ch in (" ", "\n", "\t"):
            time.sleep_ms(dot * 7)
            continue
        code = MORSE_CODE.get(ch)
        if not code:
            continue
        for sym in code:
            if time.ticks_diff(budget, time.ticks_ms()) <= 0:
                break
            beep(dot if sym == "." else dot * 3)
            time.sleep_ms(dot)
        time.sleep_ms(dot * 3)
        played += 1
        if played >= max_chars:
            break
    print("morse:", played, "chars", time.ticks_diff(time.ticks_ms(), start), "ms")
    return played > 0


def play_pattern(pat):
    """播放自定义长短节奏：. / 短 / s = 点，- / 长 / l = 划"""
    dot = MORSE_DOT_MS
    budget = time.ticks_add(time.ticks_ms(), 9000)
    start = time.ticks_ms()
    count = 0
    for ch in pat:
        if ch in (".", "短", "s", "S"):
            on = dot
        elif ch in ("-", "长", "l", "L"):
            on = dot * 3
        else:
            continue
        beep(on)
        time.sleep_ms(dot)
        count += 1
        if time.ticks_diff(budget, time.ticks_ms()) <= 0 or count >= 40:
            break
    print("pattern:", count, "symbols", time.ticks_diff(time.ticks_ms(), start), "ms")
    return count > 0


def handle_message(m, state):
    event = m.get("event")
    if event == "open":
        print("stream opened")
        return
    if event != "message":
        return
    mid = m.get("id")
    if not valid_id(mid):
        return
    save_last_id(mid)

    tags = m.get("tags") or []
    if "esp32-status" in tags or "esp32-reply" in tags:
        return  # 自己发的消息，不处理

    if state["skip_until"] is not None:
        if time.ticks_diff(state["skip_until"], time.ticks_ms()) > 0:
            print("history skipped:", m.get("message", ""))
            return
        state["skip_until"] = None

    text = (m.get("message") or "").strip()
    cmd = text.lower()
    STATUS["last_msg"] = ((m.get("title") or "") + " " + text).strip()
    STATUS["last_msg_ticks"] = time.ticks_ms()

    if cmd in ("help", "?", "帮助"):
        print("cmd: help")
        raise DeviceCommand(HELP_TEXT, "ESP32 Help")
    if cmd == "status":
        print("cmd: status")
        raise DeviceCommand(status_text(), "ESP32 Status")
    if cmd == "test":
        print("cmd: test")
        alert_safe(times=1, on_ms=400, off_ms=100)
        raise DeviceCommand("Test alert sent (LED flash + one beep)", "ESP32")
    if cmd == "reboot":
        print("cmd: reboot")
        raise DeviceCommand("Rebooting...", "ESP32", True)

    if cmd == "p" or cmd == "pattern":
        play_pattern(getattr(config, "MORSE_FALLBACK_WORD", "MSG"))
        return
    if cmd.startswith("p ") or cmd.startswith("pattern "):
        pat = text[2:].strip() if cmd.startswith("p ") else text[8:].strip()
        print("cmd: pattern", pat)
        play_pattern(pat)
        return

    if cmd == "m" or cmd == "morse":
        print("cmd: morse (default word)")
        play_morse(getattr(config, "MORSE_FALLBACK_WORD", "MSG"))
        return
    if cmd.startswith("m ") or cmd.startswith("morse "):
        body = text[2:].strip() if cmd.startswith("m ") else text[6:].strip()
        print("cmd: morse", body)
        play_morse(body or getattr(config, "MORSE_FALLBACK_WORD", "MSG"))
        return

    if (cmd in getattr(config, "AP_TRIGGER_WORDS", ("ap",))
            or "esp32-ap" in tags):
        print("cmd: AP mode:", text)
        ap_start(getattr(config, "CONFIG_WINDOW_S", 300))
        alert_safe(times=1, on_ms=400, off_ms=0)
        return

    print("new message:", m.get("title") or "", text)
    now = time.ticks_ms()
    if time.ticks_diff(now, state["last_alert"]) >= ALERT_DEBOUNCE_MS:
        state["last_alert"] = now
        played = getattr(config, "MORSE_ALERT", False) and play_morse(text)
        if not played:
            alert_safe()


def process_buffer(buf, state):
    """把缓冲区里完整的行都处理掉，返回剩余部分"""
    while True:
        idx = buf.find(b"\n")
        if idx < 0:
            return buf
        line = buf[:idx].strip()
        buf = buf[idx + 1:]
        if not line or line.startswith(b":"):
            continue
        try:
            m = ujson.loads(line)
        except Exception:
            continue
        handle_message(m, state)


# ---------- 手机配置页 ----------

def url_decode(s):
    s = s.replace("+", " ")
    out = []
    i = 0
    while i < len(s):
        c = s[i]
        if c == "%" and i + 2 < len(s):
            try:
                out.append(chr(int(s[i + 1:i + 3], 16)))
                i += 3
                continue
            except ValueError:
                pass
        out.append(c)
        i += 1
    return "".join(out)


def html_escape(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;")
             .replace(">", "&gt;").replace('"', "&quot;"))


def parse_form(body):
    out = {}
    try:
        text = body.decode()
    except Exception:
        return out
    for pair in text.split("&"):
        if not pair:
            continue
        k, _, v = pair.partition("=")
        out[url_decode(k)] = url_decode(v)
    return out


SCAN = {"ts": 0, "list": []}


DEFAULT_NTFY_HOST = "ntfy.sh"


def url_parts():
    """返回 (scheme, host, topic)。未配置时默认官方服务器 ntfy.sh"""
    saved = load_settings()
    scheme = (saved.get("scheme") or "").strip().lower()
    host = (saved.get("host") or "").strip()
    topic = (saved.get("topic") or "").strip()
    if scheme not in ("http", "https"):
        scheme = ""
    if host and topic:
        return scheme or "https", host, topic
    u = (saved.get("url") or config.NTFY_URL or "").strip()
    if u:
        scheme = "http" if u.startswith("http://") else "https"
        u = u.split("://", 1)[-1]
    else:
        scheme = "https"
        u = DEFAULT_NTFY_HOST
    host, _, topic = u.partition("/")
    return scheme, host, topic.strip("/")


def scan_wifi(force=False):
    now = time.ticks_ms()
    if not force and SCAN["list"] and time.ticks_diff(now, SCAN["ts"]) < 600000:
        return SCAN["list"]
    out = []
    try:
        wlan = network.WLAN(network.STA_IF)
        if not wlan.active():
            wlan.active(True)
            time.sleep_ms(300)
        seen = []
        for ap in wlan.scan():
            try:
                ssid = ap[0].decode()
            except Exception:
                ssid = str(ap[0])
            if not ssid or ssid in seen:
                continue
            seen.append(ssid)
            out.append((ssid, ap[3]))
        out.sort(key=lambda x: -x[1] if x[1] is not None else 999)
    except Exception as e:
        print("scan err:", e)
    SCAN["list"] = out
    SCAN["ts"] = now
    return out


def page_html():
    scheme, host, topic = url_parts()
    scheme_opts = ""
    for sc in ("https", "http"):
        scheme_opts += "<option value=%s%s>%s</option>" % (
            sc, " selected" if sc == scheme else "", sc)

    try:
        cur_ssid = wifi_credentials()[0]
    except Exception:
        cur_ssid = ""   # 还没配 WiFi 时也要能打开配置页
    wlan = network.WLAN(network.STA_IF)
    ip = wlan.ifconfig()[0] if wlan.isconnected() else "未连接"
    uptime_min = time.ticks_ms() // 60000

    nets = scan_wifi()
    names = [n[0] for n in nets]
    if cur_ssid and cur_ssid not in names:
        nets = [(cur_ssid, None)] + nets
    opts = ""
    for ssid, rssi in nets:
        sel = " selected" if ssid == cur_ssid else ""
        label = ssid if rssi is None else "%s (%d dBm)" % (ssid, rssi)
        opts += "<option value=\"%s\"%s>%s</option>" % (
            html_escape(ssid), sel, html_escape(label))

    return (
        "<!doctype html><html lang=zh><head><meta charset=utf-8>"
        "<meta name=viewport content=\"width=device-width,initial-scale=1\">"
        "<title>ESP32</title><style>"
        "body{font-family:system-ui,sans-serif;margin:18px;max-width:420px;color:#222}"
        "h1{font-size:18px;margin:0 0 4px}"
        ".sub{color:#999;font-size:13px;margin-bottom:20px}"
        "label{display:block;font-size:13px;color:#666;margin:14px 0 5px}"
        "input,select{width:100%%;box-sizing:border-box;padding:10px;font-size:16px;"
        "border:1px solid #ddd;border-radius:8px;background:#fff}"
        ".row{display:flex;gap:8px}"
        "button{width:100%%;margin-top:22px;padding:13px;font-size:16px;border:0;"
        "border-radius:9px;background:#0a7;color:#fff}"
        "a{color:#0a7;font-size:12px}"
        ".mk{font-weight:700;margin-left:2px}.rd{color:#d33}.gr{color:#0a7}"
        ".eye{flex:0 0 48px;margin:0;padding:12px 0;font-size:16px;background:#f0f0f0;"
        "color:#333}"
        "#tip{color:#d33;font-size:13px;margin-top:12px}</style></head><body>"
        "<h1>ESP32 通知器</h1>"
        "<div class=sub>%s · %s · %s 分钟</div>"
        "<form method=post action=/config id=f>"
        "<label for=host>订阅服务器 <b class=\"mk rd\" id=mh>*</b></label>"
        "<div class=row>"
        "<div style=\"flex:0 0 104px\"><select name=scheme>%s</select></div>"
        "<div style=\"flex:1\"><input name=host id=host value=\"%s\""
        " placeholder=\"ntfy.example.com\"></div>"
        "</div>"
        "<label for=topic>频道 <b class=\"mk rd\" id=mt>*</b></label>"
        "<input name=topic id=topic value=\"%s\" placeholder=\"如 your-topic\">"
        "<label for=ssid>WiFi <a href=/scan style=\"float:right\">重新扫描</a>"
        "<b class=\"mk rd\" id=mw>*</b></label>"
        "<select name=ssid id=ssid>%s<option value=\"\">自定义 SSID…</option></select>"
        "<input name=ssid_other id=ssid_other placeholder=\"输入 WiFi 名称\""
        " style=\"margin-top:8px\" hidden disabled>"
        "<label for=password>WiFi 密码</label>"
        "<div class=row>"
        "<div style=\"flex:1\"><input name=password id=password type=password"
        " placeholder=\"不改请留空\" autocomplete=off></div>"
        "<button type=button class=eye id=eye aria-label=\"显示密码\">👁</button>"
        "</div>"
        "<div id=tip hidden></div>"
        "<button type=submit>保存并重连</button></form>"
        "<script>"
        "var H=document.getElementById('host'),T=document.getElementById('topic'),"
        "S=document.getElementById('ssid'),O=document.getElementById('ssid_other'),"
        "P=document.getElementById('password'),E=document.getElementById('eye'),"
        "TIP=document.getElementById('tip');"
        "function mark(id,ok){var m=document.getElementById(id);"
        "m.textContent=ok?'✓':'*';m.className='mk '+(ok?'gr':'rd');}"
        "function isCustom(){return S.value==='';}"
        "function ssidVal(){return isCustom()?O.value.trim():S.value;}"
        "function sync(){var c=isCustom(),a=H.value.trim()!=='',"
        "b=T.value.trim()!=='',d=ssidVal()!=='';"
        "O.hidden=!c;O.disabled=!c;mark('mh',a);mark('mt',b);mark('mw',d);"
        "if(a&&b&&d){TIP.hidden=true;}}"
        "H.oninput=sync;T.oninput=sync;O.oninput=sync;"
        "S.onchange=function(){sync();if(isCustom()){try{O.focus();}catch(e){}}};"
        "E.onclick=function(){var show=P.type==='password';"
        "P.type=show?'text':'password';E.textContent=show?'🙈':'👁';"
        "E.setAttribute('aria-label',show?'隐藏密码':'显示密码');return false;};"
        "document.getElementById('f').onsubmit=function(){"
        "sync();var el=null,msg='';"
        "if(H.value.trim()===''){el=H;msg='请填写订阅服务器';}"
        "else if(T.value.trim()===''){el=T;msg='请填写频道';}"
        "else if(ssidVal()===''){el=isCustom()?O:S;msg='请选择或填写 WiFi 名称';}"
        "if(el){TIP.textContent=msg;TIP.hidden=false;"
        "try{el.focus();}catch(e){}return false;}"
        "return true;};"
        "sync();"
        "</script>"
        "</body></html>"
    ) % (html_escape(ip), html_escape(wifi_ssid_now() or "-"), uptime_min,
         scheme_opts, html_escape(host), html_escape(topic), opts)


SAVED_HTML = (
    "<!doctype html><html lang=zh><head><meta charset=utf-8>"
    "<meta name=viewport content=\"width=device-width,initial-scale=1\">"
    "<title>已保存</title></head>"
    "<body style=\"font-family:system-ui;margin:24px;color:#222\">"
    "<h2 style=\"font-size:18px\">已保存</h2>"
    "<p style=\"color:#999;font-size:14px\">热点即将关闭，板子回到正常工作。</p>"
    "</body></html>"
)

ERROR_HTML = (
    "<!doctype html><html lang=zh><head><meta charset=utf-8>"
    "<meta name=viewport content=\"width=device-width,initial-scale=1\">"
    "<title>保存失败</title></head>"
    "<body style=\"font-family:system-ui;margin:24px;color:#222\">"
    "<h2 style=\"font-size:18px\">保存失败</h2>"
    "<p style=\"color:#999;font-size:14px\">主机或频道不合法，请检查后重试。</p>"
    "<p><a href=/ style=\"color:#0a7\">返回</a></p>"
    "</body></html>"
)


def http_respond(conn, body, status="200 OK", ctype="text/html; charset=utf-8",
                 headers=None):
    if isinstance(body, str):
        body = body.encode()
    extra = ""
    if headers:
        for k, v in headers:
            extra += "%s: %s\r\n" % (k, v)
    head = ("HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n%s"
            "Connection: close\r\n\r\n" % (status, ctype, len(body), extra))
    payload = head.encode() + body
    try:
        conn.settimeout(5)
    except Exception:
        pass
    sent = 0
    while sent < len(payload):
        try:
            n = conn.send(payload[sent:])
        except OSError as e:
            if getattr(e, "errno", None) in EAGAIN_ERRNOS:
                time.sleep_ms(10)
                continue
            raise
        if not n:
            time.sleep_ms(10)
            continue
        sent += n
    time.sleep_ms(20)


def read_request(conn):
    conn.settimeout(2)
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(512)
        if not chunk:
            break
        data += chunk
        if len(data) > 4096:
            break
    head, _, body = data.partition(b"\r\n\r\n")
    if not head:
        return None
    lines = head.split(b"\r\n")
    parts = lines[0].split(b" ")
    if len(parts) < 2:
        return None
    method = parts[0].decode()
    path = parts[1].decode().split("?", 1)[0]
    headers = {}
    for ln in lines[1:]:
        if b":" in ln:
            k, v = ln.split(b":", 1)
            headers[k.strip().lower()] = v.strip()
    clen = 0
    if b"content-length" in headers:
        try:
            clen = int(headers[b"content-length"].decode())
        except ValueError:
            clen = 0
    while len(body) < clen:
        chunk = conn.recv(512)
        if not chunk:
            break
        body += chunk
    return method, path, headers, body


def status_json():
    return ujson.dumps(status_data())


def handle_http(conn):
    """返回 True 表示配置已变更，需要重连消息流"""
    req = read_request(conn)
    if req is None:
        http_respond(conn, "bad request", "400 Bad Request")
        return False
    method, path, headers, body = req

    # 配置页（含苹果门户探测路径，返回 200 即可触发 iOS 弹窗）
    if method == "GET" and path in ("/", "/index.html",
                                    "/hotspot-detect.html",
                                    "/library/test/success.html"):
        http_respond(conn, page_html())
        return False

    if method == "GET" and path == "/scan":
        scan_wifi(force=True)
        http_respond(conn, "<html><meta http-equiv=refresh content='0;url=/'>"
                     "<p>扫描完成，<a href=/>返回</a></p></html>")
        return False

    if method == "GET" and path == "/status":
        http_respond(conn, status_json(), ctype="application/json; charset=utf-8")
        return False

    if method == "GET" and path == "/reboot":
        http_respond(conn, "<html><meta charset=utf-8><p>重启中…</p></html>")
        time.sleep_ms(400)
        machine.reset()

    if method == "GET":
        # 陌生 Host / 门户探测路径 → 302 到配置页，触发系统弹窗
        wlan = network.WLAN(network.STA_IF)
        sta_ip = wlan.ifconfig()[0] if wlan.isconnected() else ""
        host = headers.get(b"host", b"").decode().lower().split(":")[0]
        portal_ip = AP_INFO["ip"] or sta_ip
        if portal_ip and (path in CAPTIVE_PATHS or
                          (host and host not in (AP_INFO["ip"], sta_ip))):
            portal_url = "http://%s/" % portal_ip
            http_respond(conn,
                         "<html><meta charset=utf-8>"
                         "<meta http-equiv=refresh content='0; url=%s'>"
                         "<p>正在打开配置页 <a href='%s'>%s</a></p></html>"
                         % (portal_url, portal_url, portal_url),
                         status="302 Found", headers=[("Location", portal_url)])
            return False
        http_respond(conn, page_html())
        return False

    if method == "POST" and path == "/config":
        form = parse_form(body)
        host = (form.get("host") or "").strip()
        topic = (form.get("topic") or "").strip()
        scheme = (form.get("scheme") or "https").strip().lower()
        if "://" in host:            # 主机栏里带了协议也认
            scheme, host = host.split("://", 1)
            scheme = scheme.lower()
        if scheme != "http":
            scheme = "https"
        host = host.split("/", 1)[0].strip()
        if not (host and valid_topic(topic)):
            print("config rejected:", host, topic)
            http_respond(conn, ERROR_HTML)
            return False
        url = "%s://%s/%s" % (scheme, host, topic)

        conf = load_settings()
        changed = conf.get("url") != url
        conf["url"] = url
        conf["scheme"] = scheme
        conf["host"] = host
        conf["topic"] = topic
        ssid = (form.get("ssid_other") or "").strip() or (form.get("ssid") or "").strip()
        pwd = form.get("password") or ""
        if ssid:
            if not pwd:                 # 留空 = 不修改
                if conf.get("ssid") == ssid:
                    pwd = conf.get("password", "")
                if not pwd:
                    cfg_ssid, cfg_pwd = config_wifi()
                    if cfg_ssid == ssid:
                        pwd = cfg_pwd or ""
            if (conf.get("ssid") != ssid or conf.get("password") != pwd
                    or not conf.get("ssid")):
                conf["ssid"] = ssid
                conf["password"] = pwd
                changed = True
        save_settings(conf)
        if changed:
            print("config ->", url, "ssid:", conf.get("ssid") or "(config)")
            try:
                os.remove(LAST_ID_FILE)   # 话题变了，游标作废
            except OSError:
                pass
        http_respond(conn, SAVED_HTML)
        time.sleep_ms(300)              # 让响应先发出去
        WEB["changed"] = True
        if AP_STATE["on"]:
            ap_stop()
        return True

    http_respond(conn, "not found", "404 Not Found")
    return False


def open_web(bind_ip):
    """必须绑定具体 IP：绑 0.0.0.0 时 AP+STA 共存会发错网卡丢包"""
    if not getattr(config, "WEB_ENABLED", True):
        return None
    try:
        s = usocket.socket(usocket.AF_INET, usocket.SOCK_STREAM)
        s.setsockopt(usocket.SOL_SOCKET, usocket.SO_REUSEADDR, 1)
        s.bind((bind_ip, getattr(config, "WEB_PORT", 80)))
        s.listen(2)
        s.setblocking(False)
        return s
    except Exception as e:
        print("web server err", bind_ip, e)
        return None


# ---------- 上线播报 ----------

def announce_ip():
    """开机把配置页地址发到 ntfy，手机 ntfy 里直接能看到 IP"""
    if not getattr(config, "ANNOUNCE_IP", True):
        return
    try:
        wlan = network.WLAN(network.STA_IF)
        if not wlan.isconnected():
            return
        ip = wlan.ifconfig()[0]
        if STATUS["announced_ip"] == ip:
            return
        msg = "板子在线: http://%s/  订阅: %s" % (ip, current_url())
        if AP_INFO["ip"]:
            msg += "  (手机连热点 %s → http://%s/)" % (AP_INFO["ssid"], AP_INFO["ip"])
        r = urequests.post(current_url(), data=msg.encode(),
                           headers={"X-Title": "ESP32 在线",
                                    "X-Tags": "esp32-status"},
                           timeout=5)
        r.close()
        STATUS["announced_ip"] = ip
        print("announced:", msg)
    except Exception as e:
        print("announce err:", e)


# ---------- 配置热点（AP）+ DNS 劫持 ----------

AP_INFO = {"ip": "", "ssid": ""}
AP_STATE = {"on": False, "until": 0}
BUTTON = {"since": 0, "fired": False}
LED_HINT = {"next": 0}
WEB = {"ap_sock": None, "dns": None, "ap_bind": None, "changed": False}


def ap_start(window_s=0):
    if not getattr(config, "AP_ENABLED", True):
        return False
    try:
        ap = network.WLAN(network.AP_IF)
        ap.active(True)
        ssid = getattr(config, "AP_SSID", "esp32-ntfy")
        pwd = getattr(config, "AP_PASSWORD", "")
        ch = getattr(config, "AP_CHANNEL", 6)
        if pwd:
            ap.config(essid=ssid, password=pwd, channel=ch)
        else:
            ap.config(essid=ssid, channel=ch)
        time.sleep_ms(300)
        if not ap.active():
            print("AP failed to start")
            return False
        AP_INFO["ip"] = ap.ifconfig()[0]
        AP_INFO["ssid"] = ssid
        AP_STATE["on"] = True
        AP_STATE["until"] = (time.ticks_add(time.ticks_ms(), window_s * 1000)
                             if window_s else 0)
        ensure_servers()
        try:
            scan_wifi(force=True)  # 趁还没有客户端先扫描，避免翻页时干扰 AP
        except Exception:
            pass
        print("AP on: %s -> http://%s/ (window %ss)" % (ssid, AP_INFO["ip"], window_s))
        return True
    except Exception as e:
        print("AP start err:", e)
        return False


def ap_stop():
    if not AP_STATE["on"]:
        return
    AP_STATE["on"] = False
    AP_STATE["until"] = 0
    for key in ("ap_sock", "dns"):
        sock = WEB.get(key)
        if sock:
            try:
                sock.close()
            except Exception:
                pass
            WEB[key] = None
    try:
        network.WLAN(network.AP_IF).active(False)
    except Exception as e:
        print("AP stop err:", e)
    AP_INFO["ip"] = ""
    AP_INFO["ssid"] = ""
    print("AP off")


def poll_housekeeping():
    """按键长按切配网模式 + 配网窗口超时 + 配网指示闪灯"""
    try:
        if button is not None:
            pressed = button.value() == 0
        else:
            pressed = False
    except Exception:
        pressed = False
    now = time.ticks_ms()
    if pressed:
        if BUTTON["since"] == 0:
            BUTTON["since"] = now
        elif (not BUTTON["fired"] and
              time.ticks_diff(now, BUTTON["since"]) >=
              getattr(config, "BUTTON_HOLD_MS", 3000)):
            BUTTON["fired"] = True
            if AP_STATE["on"]:
                ap_stop()
            else:
                ap_start(getattr(config, "CONFIG_WINDOW_S", 300))
    else:
        BUTTON["since"] = 0
        BUTTON["fired"] = False

    if AP_STATE["on"] and AP_STATE["until"]:
        if time.ticks_diff(AP_STATE["until"], time.ticks_ms()) <= 0:
            print("config window expired")
            ap_stop()

    if AP_STATE["on"]:
        if time.ticks_diff(now, LED_HINT["next"]) >= 0:
            LED_HINT["next"] = time.ticks_add(
                now, getattr(config, "AP_BLINK_MS", 1000))
            led(1)
            time.sleep_ms(50)
            led(0)


def open_dns():
    if not getattr(config, "CAPTIVE_DNS", True) or not AP_INFO["ip"]:
        return None
    try:
        s = usocket.socket(usocket.AF_INET, usocket.SOCK_DGRAM)
        s.setsockopt(usocket.SOL_SOCKET, usocket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", 53))
        s.setblocking(False)
        return s
    except Exception as e:
        print("dns server err:", e)
        return None


def dns_serve(sock):
    """把所有 A 记录解析到板子，手机连热点后自动弹配置页"""
    try:
        data, addr = sock.recvfrom(512)
    except OSError:
        return
    if len(data) < 12 or data[2] & 0x80:
        return
    i = 12
    n = len(data)
    while i < n and data[i] != 0:
        if data[i] & 0xC0:
            i += 1
            break
        i += 1 + data[i]
    qend = i + 1 + 4
    if qend > n:
        return
    question = data[12:qend]
    qtype = data[qend - 4:qend - 2]
    if qtype != b"\x00\x01":
        # 非 A 查询（如 AAAA）：回 NOERROR + 0 答案，让手机尽快回落 IPv4
        try:
            sock.sendto(data[:2] + b"\x81\x80" +
                        b"\x00\x01\x00\x00\x00\x00\x00\x00" + question, addr)
        except OSError:
            pass
        return
    answer = (b"\xc0\x0c" + b"\x00\x01\x00\x01" + b"\x00\x00\x00\x00" +
              b"\x00\x04" + bytes(int(x) for x in AP_INFO["ip"].split(".")))
    try:
        sock.sendto(data[:2] + b"\x81\x80" + b"\x00\x01\x00\x01\x00\x00\x00\x00" +
                    question + answer, addr)
    except OSError:
        pass

def ensure_servers():
    """只在配网模式开 HTTP 服务（局域网入口已移除）"""
    ap_ip = AP_INFO["ip"] if AP_STATE["on"] else ""
    if ap_ip and (WEB["ap_sock"] is None or WEB["ap_bind"] != ap_ip):
        if WEB["ap_sock"]:
            try:
                WEB["ap_sock"].close()
            except Exception:
                pass
        WEB["ap_sock"] = open_web(ap_ip)
        WEB["ap_bind"] = ap_ip if WEB["ap_sock"] else None
    if WEB["dns"] is None and ap_ip and getattr(config, "CAPTIVE_DNS", True):
        WEB["dns"] = open_dns()


def serve_once():
    """处理一个配网页请求或一条 DNS 查询，返回 True 表示配置已变更"""
    if WEB["ap_sock"]:
        conn = None
        try:
            conn, _ = WEB["ap_sock"].accept()
        except OSError as e:
            if getattr(e, "errno", None) not in EAGAIN_ERRNOS:
                print("web accept err:", e)
                try:
                    WEB["ap_sock"].close()
                except Exception:
                    pass
                WEB["ap_sock"] = None
        if conn:
            try:
                r = handle_http(conn)
                time.sleep_ms(150)
                return r
            except Exception as e:
                print("http err:", e)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
    if WEB["dns"]:
        dns_serve(WEB["dns"])
    return False


# ---------- 长连接 ----------

def listen(wdt):
    """长连接接收消息 + 处理手机配置页；断开/超时抛异常，由外层重连"""
    since = load_last_id() or "all"
    url = "%s/json?since=%s" % (current_url(), since)
    print("streaming", url)

    r = None
    gc.collect()
    try:
        r = urequests.get(url, stream=True, timeout=CONNECT_TIMEOUT_S)
        code = r.status_code
        if 400 <= code < 500 and code not in (408, 429):
            raise BadSinceError("HTTP %d" % code)
        if code != 200:
            raise OSError("HTTP %d" % code)

        sock = r.raw
        try:
            sock.setblocking(False)  # 非阻塞：Ctrl-C、看门狗、配置页都能及时响应
        except Exception:
            pass

        state = {
            "last_alert": time.ticks_add(time.ticks_ms(), -ALERT_DEBOUNCE_MS),
            "skip_until": (time.ticks_add(time.ticks_ms(), LIVE_SKIP_MS)
                           if since == "all" else None),
        }
        buf = b""
        last_data = time.ticks_ms()

        while True:
            if wdt:
                wdt.feed()
            chunk = None
            try:
                chunk = sock.read(READ_CHUNK)
            except OSError as e:
                if getattr(e, "errno", None) not in EAGAIN_ERRNOS:
                    raise
            if chunk:
                buf += chunk
                last_data = time.ticks_ms()
                buf = process_buffer(buf, state)
            elif time.ticks_diff(time.ticks_ms(), last_data) > STREAM_IDLE_MS:
                raise OSError("stream idle for %ds" % (STREAM_IDLE_MS // 1000))
            if WEB["changed"]:
                WEB["changed"] = False
                print("config changed, reconnecting stream")
                if AP_STATE["on"]:
                    ap_stop()
                return
            poll_housekeeping()
            time.sleep_ms(LOOP_SLEEP_MS)
    finally:
        if r is not None:
            try:
                r.close()
            except Exception:
                pass


# ---------- 主循环 ----------

def main():
    # 软复位不会清空 WiFi 协议栈，旧 socket 会残留；先彻底重启一次接口
    try:
        network.WLAN(network.STA_IF).active(False)
        network.WLAN(network.AP_IF).active(False)
        time.sleep_ms(200)
    except Exception:
        pass

    try:
        wdt = WDT(timeout=getattr(config, "WDT_TIMEOUT_MS", 180000))
    except Exception:
        wdt = None

    if getattr(config, "BOOT_BEEP", True):
        alert_safe(times=1, on_ms=BOOT_BEEP_MS, off_ms=0)

    if getattr(config, "AP_ENABLED", True):
        saved = load_settings()
        if not (saved.get("ssid") or config_wifi()[0]):
            ap_start(0)   # 没有 WiFi 配置：常开配网，保存后自动关闭
    ensure_servers()

    failures = 0
    while True:
        # 配网模式：只服务网页，完全不跑消息流，保证页面响应
        if AP_STATE["on"]:
            try:
                if wdt:
                    wdt.feed()
                serve_once()
                poll_housekeeping()
                if WEB["changed"]:
                    WEB["changed"] = False
                    ap_stop()
            except Exception as e:
                print("config mode err:", e)
            time.sleep_ms(50)
            continue

        started = time.ticks_ms()
        try:
            wifi_connect(wdt)
            if not AP_STATE["on"]:
                # 兜底：软复位后偶尔残留热点，正常模式下强制关掉
                try:
                    if network.WLAN(network.AP_IF).active():
                        network.WLAN(network.AP_IF).active(False)
                        print("AP leftover turned off")
                except Exception:
                    pass
            ensure_servers()   # STA 起来后再建监听 socket
            announce_ip()
            listen(wdt)
            failures = 0
            delay = 1
        except DeviceCommand as cmd:
            print("reply:", cmd.title)
            time.sleep_ms(300)
            gc.collect()
            ok = publish_reply(cmd.text, cmd.title)
            if cmd.reboot:
                print("reboot, reply ok =", ok)
                time.sleep_ms(1000)
                machine.reset()
            failures = 0
            delay = 1
        except BadSinceError as e:
            print("bad since id (%s), clearing history marker" % e)
            try:
                os.remove(LAST_ID_FILE)
            except OSError:
                pass
            failures += 1
            delay = getattr(config, "RECONNECT_MIN_S", 2)
        except Exception as e:
            lived_s = time.ticks_diff(time.ticks_ms(), started) // 1000
            STATUS["last_error"] = "%s" % e
            STATUS["reconnects"] += 1
            print("error #%d (%ss): %s" % (failures + 1, lived_s, e))
            if lived_s >= STABLE_SESSION_S:
                failures = 0  # 刚才稳定过，不计入连续失败
            failures += 1
            if failures >= 3:
                wifi_reset()
            exponent = min(failures - 1, 5)
            delay = min(getattr(config, "RECONNECT_MIN_S", 2) << exponent,
                        getattr(config, "RECONNECT_MAX_S", 60))
        gc.collect()
        wait_until = time.ticks_add(time.ticks_ms(), delay * 1000)
        while time.ticks_diff(wait_until, time.ticks_ms()) > 0:
            poll_housekeeping()
            time.sleep_ms(50)


main()
