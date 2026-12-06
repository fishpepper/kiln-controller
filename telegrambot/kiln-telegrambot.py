#!/usr/bin/env python3
'''
kiln-telegrambot: Telegram watchdog for the kiln controller.

Runs on a SEPARATE machine (not the kiln Pi), so it also notices when the
Pi itself dies or drops off the network. It
  - follows the controller state via the websocket <url>/status
  - is armed while a firing runs: alerts (controller unreachable, control
    loop stalled, sensor stale, too hot, run started/finished/aborted)
  - sends a status message every status_interval while firing
  - /status, /log, /stop and /relays_off (stop + relays with confirm button)
  - emergency actions run on the Pi via a restricted ssh key
    (pi/kiln-emergency-stop.sh)

Configuration: ~/.kiln_controller (INI), see kiln-telegrambot.conf.example.
Never commit that file, it holds the bot token.
'''
import argparse
import configparser
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from urllib.parse import urlparse

log = logging.getLogger("kiln-telegrambot")

DEFAULT_CONFIG = "~/.kiln_controller"
EXIT_NO_CONFIG = 3            # systemd: RestartPreventExitStatus=3
TELEGRAM_MAX = 4000           # message limit is 4096, keep some room

DEFAULTS = {
    "telegram": {
        "token": "",
        "chat_id": "",
    },
    "kiln": {
        "url": "http://kiln:8081",
        "ssh": "pi@kiln",
        "ssh_key": "",
        "ssh_timeout": "30",
        "temp_unit": "C",
    },
    "alerts": {
        "status_interval": "3600",
        "controller_silent": "30",
        "loop_stall": "60",
        "overtemp_delta": "25",
        "overtemp_minutes": "5",
        "stop_confirm": "120",
        "api_stop_wait": "10",
        "stop_followup": "60",
        "tick": "1",
    },
}


class ConfigError(Exception):
    pass


class Config:
    '''flat attribute access: cfg.url, cfg.controller_silent, ...'''
    def __init__(self, parser):
        t, k, a = parser["telegram"], parser["kiln"], parser["alerts"]
        self.token = t.get("token", "").strip()
        chat_id = t.get("chat_id", "").strip()
        if not self.token or not chat_id:
            raise ConfigError("[telegram] token and chat_id must be set")
        try:
            self.chat_id = int(chat_id)
        except ValueError:
            raise ConfigError("[telegram] chat_id must be a number, got %r" % chat_id)
        self.url = k.get("url").rstrip("/")
        self.ssh = k.get("ssh")
        key = k.get("ssh_key", "").strip()
        self.ssh_key = os.path.expanduser(key) if key else None
        self.ssh_timeout = k.getfloat("ssh_timeout")
        self.temp_unit = "°" + k.get("temp_unit").upper()
        self.host = urlparse(self.url).hostname
        for name in DEFAULTS["alerts"]:
            setattr(self, name, a.getfloat(name))


def load_config(path):
    '''returns Config, raises ConfigError'''
    path = os.path.expanduser(path)
    if not os.path.isfile(path):
        raise ConfigError("%s not found" % path)
    parser = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    parser.read_dict(DEFAULTS)
    try:
        parser.read(path)
        return Config(parser)
    except (configparser.Error, ValueError) as e:
        raise ConfigError("%s: %s" % (path, e))


########################################################################
# formatting helpers

def fmt_duration(seconds):
    seconds = max(0, int(seconds))
    h, rest = divmod(seconds, 3600)
    return "%d:%02d h" % (h, rest // 60)


def trim(text, limit=TELEGRAM_MAX):
    if len(text) <= limit:
        return text
    return "…" + text[-(limit - 1):]


def format_status(state, unit="°C"):
    if state is None:
        return "❓ no state received from the controller yet"
    lines = ["%s%s" % (state.get("state"),
        (" – " + state["profile"]) if state.get("profile") else "")]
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
# is the Pi itself alive? (used when the controller is unreachable)

def probe_host(host, run=subprocess.run, ssh_port=22):
    '''returns a one-line diagnosis'''
    if not host:
        return "no host to check"
    try:
        pong = run(["ping", "-c", "2", "-W", "2", host],
                   capture_output=True, timeout=10).returncode == 0
    except Exception:
        pong = False
    try:
        with socket.create_connection((host, ssh_port), timeout=5):
            ssh_ok = True
    except OSError:
        ssh_ok = False
    if ssh_ok:
        return "🖥 Pi %s answers %sssh → controller process down or hung" % (
            host, "ping + " if pong else "")
    if pong:
        return "🖥 Pi %s answers ping but not ssh → Pi overloaded or booting?" % host
    return "🖥 Pi %s not reachable at all → Pi down or network problem" % host


########################################################################
# alert logic (no I/O except the optional probe: fed with states and time)

class Monitor:
    RUN_STATES = ("RUNNING", "PAUSED")

    def __init__(self, cfg, now, probe=None):
        self.cfg = cfg
        self.probe = probe or (lambda: None)
        self.started = now
        self.armed = False              # a firing is being watched
        self.prev_state = None          # last seen oven state string
        self.silent_alerted = False
        self.reset()

    def reset(self):
        '''fresh per-run alert state'''
        self.loop_alerted = False
        self.sensor_alerted = False
        self.sensor_stale_since = None
        self.hot_since = None
        self.hot_alerted = False
        self.last_status = None

    def arm(self, now):
        self.armed = True
        self.reset()
        self.last_status = now

    def check(self, now, state, state_time):
        '''returns a list of messages to send'''
        cfg = self.cfg
        msgs = []
        last_seen = state_time if state_time is not None else self.started
        silent_for = now - last_seen

        # 1. controller unreachable / silent
        if silent_for >= cfg.controller_silent:
            if not self.silent_alerted:
                self.silent_alerted = True
                if self.armed:
                    msg = ("🔴 CRITICAL: kiln controller unreachable for %d s during a firing!" % silent_for)
                    diag = self.probe()
                    if diag:
                        msg += "\n" + diag
                    msg += "\n/stop cuts the relays via ssh, else switch off the breaker."
                    msgs.append(msg)
                else:
                    log.info("controller unreachable for %d s (not firing, no alert)" % silent_for)
            return msgs   # state is stale, nothing else can be judged
        if state is None:
            return msgs
        cur = state.get("state")
        running = cur in self.RUN_STATES

        if self.silent_alerted:
            self.silent_alerted = False
            if self.armed:
                if running:
                    msgs.append("✅ kiln controller back, firing still %s: %s" % (cur, state.get("profile")))
                else:
                    msgs.append("⚠️ kiln controller back, but the firing is gone (state %s%s).\n"
                                "🌡 %.0f%s – watching stopped until the next run." % (
                                    cur, (", " + state["abort_reason"]) if state.get("abort_reason") else "",
                                    state.get("temperature", 0), cfg.temp_unit))
                    self.armed = False
                    self.prev_state = cur
            else:
                log.info("controller reachable again")

        # 2. run started / ended
        if running and not self.armed:
            if self.prev_state is None and state.get("runtime", 0) > 120:
                msgs.append("👀 watching firing in progress: %s" % state.get("profile"))
            else:
                msgs.append("▶️ firing started: %s" % state.get("profile"))
            self.arm(now)
        if cur == "IDLE" and self.armed:
            reason = state.get("abort_reason") or "unknown reason"
            icon = "🏁" if reason == "schedule ended" else "⚠️"
            msgs.append("%s firing ended: %s\n🌡 %.0f%s" % (
                icon, reason, state.get("temperature", 0), cfg.temp_unit))
            self.armed = False
            self.reset()
        self.prev_state = cur

        if not self.armed:
            return msgs

        # 3. control loop stalled (server alive, oven thread not)
        loop_age = state.get("last_loop_age")
        if loop_age is not None and loop_age >= cfg.loop_stall:
            if not self.loop_alerted:
                self.loop_alerted = True
                msgs.append("🔴 CRITICAL: oven control loop stalled for %d s while %s!\n"
                            "Heat is not being controlled. Use /stop." % (loop_age, cur))
        elif self.loop_alerted and loop_age is not None:
            self.loop_alerted = False
            msgs.append("✅ oven control loop running again")

        # 4. temperature sensor stale
        age = state.get("sensor_age")
        warn = state.get("sensor_stale_warning", 30)
        if age is not None and age >= warn:
            if not self.sensor_alerted:
                self.sensor_alerted = True
                self.sensor_stale_since = now - age
                msgs.append("⚠️ no temperature reading for %d s (%s), %d reconnects so far\n"
                            "heating will be cut after %d s" % (
                                age, state.get("sensor_last_error"), state.get("sensor_reconnects", 0),
                                state.get("sensor_stale_shutoff", 300)))
        elif self.sensor_alerted and age is not None:
            self.sensor_alerted = False
            down = now - self.sensor_stale_since if self.sensor_stale_since else 0
            msgs.append("✅ temperature sensor back after ~%d s (%d reconnects)" % (
                down, state.get("sensor_reconnects", 0)))

        # 5. too hot for too long (stuck SSR/contactor?)
        temp = state.get("temperature", 0)
        target = state.get("target", 0)
        u = cfg.temp_unit
        if cur == "RUNNING" and temp - target > cfg.overtemp_delta:
            if self.hot_since is None:
                self.hot_since = now
            if not self.hot_alerted and now - self.hot_since >= cfg.overtemp_minutes * 60:
                self.hot_alerted = True
                msgs.append("🔥 kiln %.0f%s ABOVE target for %d min (temp %.0f%s, target %.0f%s)\n"
                            "stuck relay? check the kiln, /stop cuts the relays" %
                            (temp - target, u, (now - self.hot_since) / 60, temp, u, target, u))
        else:
            if self.hot_alerted:
                msgs.append("✅ temperature back near target (%.0f%s / %.0f%s)" % (temp, u, target, u))
            self.hot_since = None
            self.hot_alerted = False

        # 6. periodic status while firing
        if self.last_status is None:
            self.last_status = now
        elif now - self.last_status >= cfg.status_interval:
            self.last_status = now
            msgs.append("ℹ️ status\n" + format_status(state, u))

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
        if not isinstance(data, dict) or data.get("type") == "backlog":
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
# the bot

class KilnBot:
    def __init__(self, cfg, send, feed, post=None, run=subprocess.run, now=time.time,
                 sleep=time.sleep, probe=None, dry_run=False):
        self.cfg = cfg
        self.send = send            # send(text, buttons=None) -> None
        self.feed = feed
        self.post = post or self._post
        self.run = run
        self.now = now
        self.sleep = sleep
        self.dry_run = dry_run
        self.probe = probe or (lambda: probe_host(cfg.host, run))
        self.monitor = Monitor(cfg, now(), self.probe)
        self.pending = {}           # token -> (action, expiry)
        self.stop_lock = threading.Lock()

    @staticmethod
    def _post(url, payload):
        import requests
        r = requests.post(url, json=payload, timeout=5)
        r.raise_for_status()
        return r

    # ---- ssh to the Pi (forced command kiln-emergency-stop.sh) ----
    def ssh_cmd(self, action):
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
        if self.cfg.ssh_key:
            cmd += ["-i", self.cfg.ssh_key]
        return cmd + [self.cfg.ssh, action]

    def remote(self, action):
        '''returns (ok, output lines)'''
        cmd = self.ssh_cmd(action)
        if self.dry_run:
            log.warning("DRY RUN: %s" % " ".join(cmd))
            return True, ["🧪 dry run: ssh %s %s" % (self.cfg.ssh, action)]
        try:
            r = self.run(cmd, capture_output=True, text=True, timeout=self.cfg.ssh_timeout)
        except Exception as e:
            return False, ["❌ ssh %s failed: %s" % (action, e)]
        lines = [l for l in (r.stdout or "").splitlines() if l.strip()]
        if r.returncode == 255:     # ssh itself failed (connect, auth)
            err = (r.stderr or "").strip().splitlines()
            return False, ["❌ ssh to %s failed: %s" % (self.cfg.ssh, err[-1] if err else "exit 255")]
        if r.returncode != 0 and not lines:
            lines = ["FAIL exit %d: %s" % (r.returncode, (r.stderr or "").strip()[-200:])]
        return r.returncode == 0, lines

    @staticmethod
    def pretty(lines):
        out = []
        for l in lines:
            if l.startswith("OK "):
                out.append("✅ " + l[3:])
            elif l.startswith("FAIL "):
                out.append("❌ " + l[5:])
            else:
                out.append(l)
        return out

    # ---- periodic checks ----
    def tick(self):
        state, state_time = self.feed.get()
        for msg in self.monitor.check(self.now(), state, state_time):
            self.send(msg)

    def status_text(self, probe=True):
        state, state_time = self.feed.get()
        age = self.now() - state_time if state_time else None
        if age is None or age >= self.cfg.controller_silent:
            head = ("🔴 controller unreachable during firing" if self.monitor.armed
                    else "💤 kiln offline (not firing)")
            if age is not None:
                head += ", last state %s ago" % fmt_duration(age)
            if probe:
                head += "\n" + self.probe()
            if state is None:
                return head
            return head + "\n— last known —\n" + format_status(state, self.cfg.temp_unit)
        return format_status(state, self.cfg.temp_unit)

    def log_text(self):
        ok, lines = self.remote("log")
        return trim("\n".join(lines) or "(empty)")

    # ---- confirmation buttons ----
    def ask_confirm(self, action):
        token = uuid.uuid4().hex[:8]
        self.pending[token] = (action, self.now() + self.cfg.stop_confirm)
        if action == "stop":
            text = "⚠️ Really STOP the kiln?\n(API stop + relays off via ssh)"
            label = "🛑 STOP NOW"
        else:
            text = "⚠️ Really switch the relays OFF via ssh?\n(controller keeps running)"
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
            ok, lines = self.remote("relays")
            self.send("🛑 RELAYS OFF\n" + "\n".join(self.pretty(lines)) +
                      ("" if ok else "\n‼️ not confirmed – switch off the breaker!"))
            return "done" if ok else "FAILED"
        return "unknown action"

    # ---- STOP ----
    def wait_idle(self, timeout):
        start = self.now()
        while self.now() - start < timeout:
            state, state_time = self.feed.get()
            if state and state.get("state") == "IDLE" and state_time and state_time >= start:
                return True
            self.sleep(0.5)
        return False

    def stop_sequence(self):
        with self.stop_lock:
            report = []
            state, _ = self.feed.get()
            temp_before = state.get("temperature") if state else None

            # 1. API stop
            api_ok = False
            try:
                self.post(self.cfg.url + "/api", {"cmd": "stop", "reason": "telegram"})
                api_ok = self.wait_idle(self.cfg.api_stop_wait)
                report.append("✅ API stop, controller IDLE" if api_ok
                              else "❌ API stop sent, but controller not IDLE")
            except Exception as e:
                report.append("❌ API stop failed: %s" % e)

            # 2. relays off via ssh, always
            ok, lines = self.remote("relays")
            report += self.pretty(lines)

            # 3. controller did not stop: stop the service (script: relays off again)
            if not api_ok:
                ok2, lines = self.remote("stop")
                report += self.pretty(lines)
                ok = ok or ok2

            if not ok:
                report.append("‼️ relays NOT confirmed off – switch off the breaker!")
            if temp_before is not None:
                report.append("🌡 %.0f%s" % (temp_before, self.cfg.temp_unit))
            self.send("🛑 STOP\n" + "\n".join(report))
            threading.Thread(target=self.stop_followup, args=(temp_before,), daemon=True).start()

    def stop_followup(self, temp_before, delay=None):
        delay = self.cfg.stop_followup if delay is None else delay
        self.sleep(delay)
        u = self.cfg.temp_unit
        state, state_time = self.feed.get()
        if not state or not state_time or self.now() - state_time > self.cfg.controller_silent:
            self.send("ℹ️ %d s after STOP: no temperature available (controller stopped?)" % delay)
            return
        temp = state.get("temperature", 0)
        if temp_before is None:
            self.send("ℹ️ %d s after STOP: %.0f%s" % (delay, temp, u))
            return
        delta = temp - temp_before
        icon = "✅" if delta <= 0 else "🔴"
        self.send("%s %d s after STOP: %.0f%s (%+.1f%s)%s" % (icon, delay, temp, u, delta, u,
            "" if delta <= 0 else "\nSTILL RISING – check the kiln / switch off the breaker!"))


HELP = ("/status – current kiln state\n"
        "/log – last lines of the kiln-controller log (via ssh)\n"
        "/stop – STOP the firing: API stop + relays off via ssh (with confirm)\n"
        "/relays_off – only switch the relays off via ssh (with confirm)")


########################################################################
# main (telebot wiring)

def main():
    ap = argparse.ArgumentParser(description="Telegram watchdog for the kiln controller")
    ap.add_argument("--config", default=DEFAULT_CONFIG, help="INI file (default %(default)s)")
    ap.add_argument("--dry-run", action="store_true", help="log ssh commands instead of running them")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        example = os.path.join(os.path.dirname(os.path.realpath(__file__)),
                               "kiln-telegrambot.conf.example")
        msg = ("telegram disabled: %s\n"
               "copy %s to %s and fill in token and chat_id" % (e, example, args.config))
        print(msg)
        log.info(msg.replace("\n", " "))
        sys.exit(EXIT_NO_CONFIG)
    log.info("kiln %s, ssh %s, chat id %s%s" % (cfg.url, cfg.ssh, cfg.chat_id,
             " (DRY RUN)" if args.dry_run else ""))

    import telebot
    from telebot import types

    tb = telebot.TeleBot(cfg.token)

    def send(text, buttons=None):
        markup = None
        if buttons:
            markup = types.InlineKeyboardMarkup()
            markup.row(*[types.InlineKeyboardButton(t, callback_data=d) for t, d in buttons])
        for attempt in range(3):
            try:
                tb.send_message(cfg.chat_id, trim(text), reply_markup=markup)
                return
            except Exception as e:
                log.error("telegram send failed (%d/3): %s" % (attempt + 1, e))
                time.sleep(5)

    feed = StateFeed(cfg.url)
    feed.start()
    bot = KilnBot(cfg, send, feed, dry_run=args.dry_run)

    def authorized(chat):
        if chat.id != cfg.chat_id:
            log.warning("ignoring telegram message from unauthorized chat %s" % chat.id)
            return False
        return True

    @tb.message_handler(commands=["start", "help"])
    def cmd_help(m):
        if authorized(m.chat):
            send(HELP)

    @tb.message_handler(commands=["status"])
    def cmd_status(m):
        if authorized(m.chat):
            send(bot.status_text())

    @tb.message_handler(commands=["log"])
    def cmd_log(m):
        if authorized(m.chat):
            send(bot.log_text())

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
            tb.edit_message_reply_markup(cfg.chat_id, c.message.message_id, reply_markup=None)
        except Exception as e:
            log.error("telegram callback answer failed: %s" % e)
        if answer == "cancelled" or answer.startswith("expired"):
            send(answer)

    def ticker():
        while True:
            try:
                bot.tick()
            except Exception:
                log.exception("monitor tick failed")
            time.sleep(cfg.tick)

    # give the websocket a moment so the start message shows real state
    time.sleep(3)
    threading.Thread(target=ticker, daemon=True).start()
    send("🤖 kiln-telegrambot started%s\n%s" % (" (DRY RUN)" if bot.dry_run else "",
                                                bot.status_text(probe=False)))
    tb.infinity_polling(timeout=25, long_polling_timeout=25)


if __name__ == "__main__":
    main()
