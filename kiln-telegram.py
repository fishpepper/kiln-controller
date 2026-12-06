#!/usr/bin/env python
'''
Telegram watchdog bot for the kiln controller.

Runs as a separate process (kiln-telegram.service) so it keeps working
when kiln-controller.py hangs or dies. It
  - follows the controller state via the /status websocket
  - sends alerts (controller silent, control loop stalled, sensor stale,
    too hot, run started/finished/aborted)
  - sends a status message every telegram_status_interval while firing
  - offers /status, /stop and /relays_off (both with a confirm button)

Secrets in ~/.kiln_controller (never commit them):
    TELEGRAM_TOKEN=123456:abc...
    TELEGRAM_CHAT_ID=987654321
'''
import json
import logging
import os
import pwd
import subprocess
import sys
import threading
import time
import uuid

script_dir = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, script_dir)
import config

log = logging.getLogger("kiln-telegram")

SECRETS_NAME = ".kiln_controller"
EXIT_NO_SECRETS = 3   # systemd: RestartPreventExitStatus=3


########################################################################
# secrets

def secrets_paths():
    paths = [os.path.expanduser(os.path.join("~", SECRETS_NAME))]
    try:
        # the service runs as root, so also look in the home of the user
        # owning the kiln-controller directory (e.g. /home/pi)
        owner_home = pwd.getpwuid(os.stat(script_dir).st_uid).pw_dir
        p = os.path.join(owner_home, SECRETS_NAME)
        if p not in paths:
            paths.append(p)
    except Exception:
        pass
    return paths


def load_secrets(paths=None):
    '''returns (token, chat_id, path) or None'''
    for path in (paths or secrets_paths()):
        if not os.path.isfile(path):
            continue
        values = {}
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip().strip('"').strip("'")
        token = values.get("TELEGRAM_TOKEN")
        chat_id = values.get("TELEGRAM_CHAT_ID")
        if token and chat_id:
            return token, int(chat_id), path
        log.error("%s found but TELEGRAM_TOKEN / TELEGRAM_CHAT_ID missing" % path)
    return None


########################################################################
# formatting helpers

def fmt_duration(seconds):
    seconds = max(0, int(seconds))
    h, rest = divmod(seconds, 3600)
    return "%d:%02d h" % (h, rest // 60)


def format_status(state, reachable=True, state_age=0):
    if state is None:
        return "❓ no state received from the controller yet"
    unit = "°" + config.temp_scale.upper()
    lines = []
    if not reachable:
        lines.append("🔴 controller NOT reachable (last state %d s old)" % state_age)
    lines.append("%s%s" % (state.get("state"),
        (" – " + state["profile"]) if state.get("profile") else ""))
    lines.append("🌡 %.0f%s  target %.0f%s" % (
        state.get("temperature", 0), unit, state.get("target", 0), unit))
    if state.get("state") in ("RUNNING", "PAUSED"):
        runtime = state.get("runtime", 0)
        total = state.get("totaltime", 0)
        lines.append("⏱ %s elapsed, %s left" % (fmt_duration(runtime), fmt_duration(total - runtime)))
        lines.append("📈 %.0f%s/h (target %.0f%s/h)" % (
            state.get("heat_rate", 0), unit, state.get("target_heat_rate", 0), unit))
        out = (state.get("pidstats") or {}).get("out")
        if out is not None:
            lines.append("🔥 heater %.0f %%" % (out * 100))
        if state.get("catching_up"):
            lines.append("⏸ schedule waiting for kiln (catching up)")
    if "sensor_age" in state:
        lines.append("🔌 sensor: last reading %.0f s ago, %d errors, %d reconnects" % (
            state.get("sensor_age", 0), state.get("sensor_errors", 0),
            state.get("sensor_reconnects", 0)))
    if state.get("state") == "IDLE" and state.get("abort_reason"):
        lines.append("last run ended: %s" % state["abort_reason"])
    return "\n".join(lines)


########################################################################
# alert logic (pure, no I/O: fed with states and the current time)

class Monitor:
    def __init__(self, now):
        self.started = now
        self.prev_state = None          # last seen oven state string
        self.silent_alerted = False
        self.loop_alerted = False
        self.sensor_alerted = False
        self.sensor_stale_since = None
        self.hot_since = None
        self.hot_alerted = False
        self.last_status = None

    def check(self, now, state, state_time):
        '''returns a list of messages to send'''
        msgs = []
        last_seen = state_time if state_time is not None else self.started
        silent_for = now - last_seen
        running = state is not None and state.get("state") in ("RUNNING", "PAUSED")

        # 1. controller silent / unreachable
        if silent_for >= config.telegram_controller_silent:
            if not self.silent_alerted:
                self.silent_alerted = True
                if running:
                    msgs.append("🔴 CRITICAL: kiln controller not responding for %d s "
                                "while a firing was RUNNING!\nUse /stop to cut the relays." % silent_for)
                else:
                    msgs.append("⚠️ kiln controller not responding for %d s" % silent_for)
            return msgs   # state is stale, nothing else can be judged
        if self.silent_alerted:
            self.silent_alerted = False
            msgs.append("✅ kiln controller responding again")

        if state is None:
            return msgs

        # 2. run started / ended
        cur = state.get("state")
        if cur == "RUNNING" and self.prev_state not in ("RUNNING", "PAUSED"):
            msgs.append("▶️ firing started: %s" % state.get("profile"))
            self.last_status = now
        if cur == "IDLE" and self.prev_state in ("RUNNING", "PAUSED"):
            reason = state.get("abort_reason") or "unknown reason"
            icon = "🏁" if reason == "schedule ended" else "⚠️"
            msgs.append("%s firing ended: %s\n🌡 %.0f°" % (icon, reason, state.get("temperature", 0)))
            self.hot_since = None
            self.hot_alerted = False
        self.prev_state = cur

        # 3. control loop stalled (server alive, oven thread not)
        loop_age = state.get("last_loop_age")
        if running and loop_age is not None and loop_age >= config.telegram_loop_stall:
            if not self.loop_alerted:
                self.loop_alerted = True
                msgs.append("🔴 CRITICAL: oven control loop stalled for %d s while RUNNING!\n"
                            "Heat is not being controlled. Use /stop." % loop_age)
        elif self.loop_alerted and loop_age is not None and loop_age < config.telegram_loop_stall:
            self.loop_alerted = False
            msgs.append("✅ oven control loop running again")

        # 4. temperature sensor stale
        age = state.get("sensor_age")
        warn = state.get("sensor_stale_warning", 30)
        if age is not None and age >= warn:
            if not self.sensor_alerted:
                self.sensor_alerted = True
                self.sensor_stale_since = now - age
                msg = "⚠️ no temperature reading for %d s (%s), %d reconnects so far" % (
                    age, state.get("sensor_last_error"), state.get("sensor_reconnects", 0))
                if running:
                    msg += "\nheating will be cut after %d s" % state.get("sensor_stale_shutoff", 300)
                msgs.append(msg)
        elif self.sensor_alerted and age is not None:
            self.sensor_alerted = False
            down = now - self.sensor_stale_since if self.sensor_stale_since else 0
            msgs.append("✅ temperature sensor back after ~%d s (%d reconnects)" % (
                down, state.get("sensor_reconnects", 0)))

        # 5. too hot for too long (stuck SSR/contactor?)
        temp = state.get("temperature", 0)
        target = state.get("target", 0)
        if cur == "RUNNING" and temp - target > config.telegram_overtemp_alert:
            if self.hot_since is None:
                self.hot_since = now
            if (not self.hot_alerted and
                    now - self.hot_since >= config.telegram_overtemp_minutes * 60):
                self.hot_alerted = True
                msgs.append("🔥 kiln %.0f° ABOVE target for %d min (temp %.0f°, target %.0f°)\n"
                            "stuck relay? check the kiln, /stop cuts the relays" %
                            (temp - target, (now - self.hot_since) / 60, temp, target))
        else:
            if self.hot_alerted:
                msgs.append("✅ temperature back near target (%.0f° / %.0f°)" % (temp, target))
            self.hot_since = None
            self.hot_alerted = False

        # 6. periodic status while firing
        if running:
            if self.last_status is None:
                self.last_status = now
            elif now - self.last_status >= config.telegram_status_interval:
                self.last_status = now
                msgs.append("ℹ️ hourly status\n" + format_status(state))
        else:
            self.last_status = None

        return msgs


########################################################################
# controller state feed (websocket /status)

class StateFeed(threading.Thread):
    def __init__(self, base_url):
        threading.Thread.__init__(self, daemon=True)
        self.url = base_url.replace("http://", "ws://").replace("https://", "wss://") + "/status"
        self.state = None
        self.state_time = None
        self.lock = threading.Lock()

    def on_message(self, ws, message):
        try:
            data = json.loads(message)
        except ValueError:
            return
        if data.get("type") == "backlog":
            return
        with self.lock:
            self.state = data
            self.state_time = time.time()

    def get(self):
        with self.lock:
            return self.state, self.state_time

    def run(self):
        import websocket
        while True:
            try:
                ws = websocket.WebSocketApp(self.url, on_message=self.on_message)
                ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as e:
                log.error("state websocket error: %s" % e)
            time.sleep(5)


########################################################################
# emergency actions

def pin_number(pin):
    '''blinka pin object (board.D26) -> BCM number'''
    return getattr(pin, "id", pin)


def relays_off(run=subprocess.run, dry_run=False):
    '''Drive emergency relay and heater SSR outputs off directly via the GPIO
    registers (pinctrl). Works even while kiln-controller.py holds the pins
    through lgpio. Returns (ok, report-lines).'''
    report = []
    ok = True
    heat_off_level = "dh" if config.gpio_heat_invert else "dl"
    pins = [("emergency relay", pin_number(config.gpio_emergency), "dl"),
            ("heater", pin_number(config.gpio_heat), heat_off_level)]
    for name, num, level in pins:
        cmd = ["pinctrl", "set", str(num), "op", level]
        if dry_run:
            log.warning("DRY RUN: %s" % " ".join(cmd))
            report.append("🧪 %s off (dry run)" % name)
            continue
        try:
            run(cmd, check=True, capture_output=True, timeout=10)
            got = run(["pinctrl", "get", str(num)], capture_output=True, text=True, timeout=10).stdout
            want = "hi" if level == "dh" else "lo"
            if ("| %s" % want) in got:
                report.append("✅ %s off (GPIO%s %s)" % (name, num, want))
            else:
                ok = False
                report.append("❌ %s: GPIO%s readback '%s'" % (name, num, got.strip()))
        except Exception as e:
            ok = False
            report.append("❌ %s off failed: %s" % (name, e))
    if not ok and not dry_run:
        # fallback: the existing emergency-off script (blinka)
        try:
            r = run([sys.executable, os.path.join(script_dir, "emergency-off.py")],
                    capture_output=True, text=True, timeout=30)
            if "EMERGENCY-OFF DONE" in (r.stdout or ""):
                report.append("✅ emergency-off.py fallback done")
            else:
                report.append("❌ emergency-off.py fallback failed: %s" % (r.stderr or r.stdout).strip()[-200:])
        except Exception as e:
            report.append("❌ emergency-off.py fallback failed: %s" % e)
    return ok, report


########################################################################
# the bot

class KilnBot:
    def __init__(self, send, feed, post=None, run=subprocess.run, now=time.time,
                 dry_run=False):
        self.send = send            # send(text, buttons=None) -> None
        self.feed = feed
        self.post = post or self._post
        self.run = run
        self.now = now
        self.dry_run = dry_run
        self.monitor = Monitor(now())
        self.pending = {}           # token -> (action, expiry)
        self.stop_lock = threading.Lock()

    @staticmethod
    def _post(url, payload):
        import requests
        r = requests.post(url, json=payload, timeout=5)
        r.raise_for_status()
        return r

    # ---- periodic checks ----
    def tick(self):
        state, state_time = self.feed.get()
        for msg in self.monitor.check(self.now(), state, state_time):
            self.send(msg)

    def status_text(self):
        state, state_time = self.feed.get()
        age = self.now() - state_time if state_time else 0
        reachable = state_time is not None and age < config.telegram_controller_silent
        return format_status(state, reachable, age)

    # ---- confirmation buttons ----
    def ask_confirm(self, action):
        token = uuid.uuid4().hex[:8]
        self.pending[token] = (action, self.now() + config.telegram_stop_confirm_timeout)
        if action == "stop":
            text = "⚠️ Really STOP the kiln?\n(API stop + relays off directly)"
            label = "🛑 STOP NOW"
        else:
            text = "⚠️ Really switch the relays OFF directly?\n(controller keeps running)"
            label = "🛑 RELAYS OFF"
        self.send(text, buttons=[(label, "%s:%s" % (action, token)), ("Cancel", "cancel:%s" % token)])

    def on_button(self, data):
        '''returns the answer text for the button press'''
        action, _, token = data.partition(":")
        entry = self.pending.pop(token, None)
        if action == "cancel":
            return "cancelled"
        if entry is None or entry[0] != action or entry[1] < self.now():
            return "expired, send /%s again" % ("stop" if action == "stop" else "relays_off")
        if action == "stop":
            threading.Thread(target=self.stop_sequence, daemon=True).start()
            return "stopping…"
        if action == "relays":
            ok, report = relays_off(self.run, self.dry_run)
            self.send("\n".join(report))
            return "done" if ok else "FAILED"
        return "unknown action"

    # ---- STOP ----
    def wait_idle(self, timeout=10):
        end = self.now() + timeout
        while self.now() < end:
            state, state_time = self.feed.get()
            if state and state.get("state") == "IDLE" and state_time and state_time > end - timeout:
                return True
            time.sleep(0.5)
        return False

    def stop_sequence(self):
        with self.stop_lock:
            report = []
            state, _ = self.feed.get()
            temp_before = state.get("temperature") if state else None

            # 1. API stop
            api_ok = False
            try:
                self.post(config.telegram_url + "/api", {"cmd": "stop", "reason": "telegram"})
                api_ok = self.wait_idle()
                report.append("✅ API stop, controller IDLE" if api_ok else "❌ API stop sent, but controller not IDLE")
            except Exception as e:
                report.append("❌ API stop failed: %s" % e)

            # 2. relays off directly, always
            relay_ok, lines = relays_off(self.run, self.dry_run)
            report += lines

            # 3. controller did not stop: stop the service, relays off again
            if not api_ok:
                cmd = ["systemctl", "stop", "kiln-controller"]
                if self.dry_run:
                    log.warning("DRY RUN: %s" % " ".join(cmd))
                    report.append("🧪 controller service stopped (dry run)")
                else:
                    try:
                        self.run(cmd, check=True, capture_output=True, timeout=30)
                        report.append("✅ kiln-controller service stopped")
                    except Exception as e:
                        report.append("❌ systemctl stop failed: %s" % e)
                relay_ok, lines = relays_off(self.run, self.dry_run)
                report += lines

            if temp_before is not None:
                report.append("🌡 %.0f°" % temp_before)
            self.send("🛑 STOP\n" + "\n".join(report))
            threading.Thread(target=self.stop_followup, args=(temp_before,), daemon=True).start()

    def stop_followup(self, temp_before, delay=60):
        time.sleep(delay)
        state, state_time = self.feed.get()
        if not state or not state_time or self.now() - state_time > config.telegram_controller_silent:
            self.send("ℹ️ 1 min after STOP: no temperature available (controller stopped?)")
            return
        temp = state.get("temperature", 0)
        if temp_before is None:
            self.send("ℹ️ 1 min after STOP: %.0f°" % temp)
            return
        delta = temp - temp_before
        icon = "✅" if delta <= 0 else "🔴"
        self.send("%s 1 min after STOP: %.0f° (%+.1f°)%s" % (icon, temp, delta,
            "" if delta <= 0 else "\nSTILL RISING - check the kiln / switch off the breaker!"))


########################################################################
# main (telebot wiring)

def main():
    logging.basicConfig(level=config.log_level, format=config.log_format)
    secrets = load_secrets()
    if secrets is None:
        msg = ("telegram disabled: create %s with\n"
               "  TELEGRAM_TOKEN=<bot token from @BotFather>\n"
               "  TELEGRAM_CHAT_ID=<your chat id>" % secrets_paths()[0])
        print(msg)
        log.info(msg.replace("\n", " "))
        sys.exit(EXIT_NO_SECRETS)
    token, chat_id, path = secrets
    log.info("telegram: using secrets from %s, chat id %s" % (path, chat_id))

    import telebot
    from telebot import types

    tb = telebot.TeleBot(token)

    def send(text, buttons=None):
        markup = None
        if buttons:
            markup = types.InlineKeyboardMarkup()
            markup.row(*[types.InlineKeyboardButton(t, callback_data=d) for t, d in buttons])
        for attempt in range(3):
            try:
                tb.send_message(chat_id, text, reply_markup=markup)
                return
            except Exception as e:
                log.error("telegram send failed (%d/3): %s" % (attempt + 1, e))
                time.sleep(5)

    feed = StateFeed(config.telegram_url)
    feed.start()
    bot = KilnBot(send, feed, dry_run=config.simulate)

    def authorized(chat):
        if chat.id != chat_id:
            log.warning("ignoring telegram message from unauthorized chat %s" % chat.id)
            return False
        return True

    @tb.message_handler(commands=["start", "help"])
    def cmd_help(m):
        if authorized(m.chat):
            send("/status – current kiln state\n"
                 "/stop – STOP the firing: API stop + relays off (with confirm)\n"
                 "/relays_off – only switch the relays off directly (with confirm)")

    @tb.message_handler(commands=["status"])
    def cmd_status(m):
        if authorized(m.chat):
            send(bot.status_text())

    @tb.message_handler(commands=["stop"])
    def cmd_stop(m):
        if authorized(m.chat):
            bot.ask_confirm("stop")

    @tb.message_handler(commands=["relays_off"])
    def cmd_relays(m):
        if authorized(m.chat):
            bot.ask_confirm("relays")

    @tb.callback_query_handler(func=lambda c: True)
    def on_callback(c):
        if not authorized(c.message.chat):
            return
        answer = bot.on_button(c.data)
        try:
            tb.answer_callback_query(c.id, answer)
            tb.edit_message_reply_markup(chat_id, c.message.message_id, reply_markup=None)
        except Exception as e:
            log.error("telegram callback answer failed: %s" % e)
        if answer in ("cancelled",) or answer.startswith("expired"):
            send(answer)

    def ticker():
        while True:
            try:
                bot.tick()
            except Exception:
                log.exception("monitor tick failed")
            time.sleep(1)

    threading.Thread(target=ticker, daemon=True).start()
    send("🤖 kiln telegram bot started%s\n%s" % (" (DRY RUN)" if bot.dry_run else "", bot.status_text()))
    tb.infinity_polling(timeout=25, long_polling_timeout=25)


if __name__ == "__main__":
    main()
