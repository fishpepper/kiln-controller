'''Tests for kiln-telegrambot. Run: pytest telegrambot/  (or python test_telegrambot.py)'''
import importlib.util
import os
import subprocess
import tempfile
import types

HERE = os.path.dirname(os.path.realpath(__file__))
spec = importlib.util.spec_from_file_location("ktb", os.path.join(HERE, "kiln-telegrambot.py"))
ktb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ktb)


def write_conf(text):
    fd, path = tempfile.mkstemp()
    with os.fdopen(fd, "w") as f:
        f.write(text)
    return path


def make_cfg(extra=""):
    return ktb.load_config(write_conf("[telegram]\ntoken = 1:x\nchat_id = 42\n" + extra))


# ---------------------------------------------------------------- config

def test_config_defaults_and_overrides():
    cfg = make_cfg("[kiln]\nurl = http://10.0.0.5:8081/  ; comment\n[alerts]\nstatus_interval = 60\n")
    assert cfg.chat_id == 42 and cfg.token == "1:x"
    assert cfg.url == "http://10.0.0.5:8081" and cfg.host == "10.0.0.5"
    assert cfg.status_interval == 60 and cfg.controller_silent == 30
    assert cfg.ssh == "pi@kiln" and cfg.ssh_key is None and cfg.temp_unit == "°C"


def test_example_config_matches_defaults():
    cfg = ktb.load_config(os.path.join(HERE, "kiln-telegrambot.conf.example"))
    for name, value in ktb.DEFAULTS["alerts"].items():
        assert getattr(cfg, name) == float(value), name
    assert cfg.url == ktb.DEFAULTS["kiln"]["url"]


def test_config_errors():
    for text in (None, "[telegram]\ntoken = 1:x\n", "[telegram]\ntoken = 1:x\nchat_id = abc\n", "garbage"):
        path = "/nonexistent/x" if text is None else write_conf(text)
        try:
            ktb.load_config(path)
            assert False, text
        except ktb.ConfigError:
            pass


def test_missing_config_exits_3():
    r = subprocess.run(["python3", os.path.join(HERE, "kiln-telegrambot.py"), "--config", "/nonexistent/x"],
                       capture_output=True, text=True)
    assert r.returncode == 3 and "telegram disabled" in r.stdout and "conf.example" in r.stdout


# ---------------------------------------------------------------- harness

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Feed:
    state = None
    state_time = None

    def get(self):
        return self.state, self.state_time


def st(**kw):
    s = dict(state="IDLE", temperature=20, target=0, runtime=0, totaltime=0, profile=None,
             sensor_age=1, sensor_errors=0, sensor_reconnects=0, sensor_stale_warning=30,
             sensor_stale_shutoff=300, last_loop_age=1, abort_reason=None, heat_rate=0,
             target_heat_rate=0, pidstats={})
    s.update(kw)
    return s


class Harness:
    def __init__(self, extra=""):
        self.cfg = make_cfg(extra)
        self.clk = Clock()
        self.feed = Feed()
        self.sent = []
        self.calls = []
        self.posts = []
        self.post_fail = False
        self.ssh_rc = {}            # action -> returncode
        self.probes = 0
        self.bot = ktb.KilnBot(self.cfg, self.send, self.feed, post=self.post, run=self.run,
                               now=self.clk, sleep=self.sleep, probe=self.probe)

    def send(self, text, buttons=None):
        self.sent.append((text, buttons))

    def sleep(self, s):
        self.clk.t += s

    def probe(self):
        self.probes += 1
        return "🖥 Pi kiln not reachable at all"

    def post(self, url, payload):
        self.posts.append((url, payload))
        if self.post_fail:
            raise ConnectionError("refused")
        self.feed.state = dict(self.feed.state, state="IDLE", abort_reason="stop (telegram)")
        self.feed.state_time = self.clk.t + 0.1

    def run(self, cmd, **kw):
        self.calls.append(cmd)
        action = cmd[-1]
        rc = self.ssh_rc.get(action, 0)
        out = {"relays": "OK emergency relay off (GPIO26 lo)\nOK heater off (GPIO4 lo)\n",
               "stop": "OK kiln-controller service stopped\nOK emergency relay off (GPIO26 lo)\nOK heater off (GPIO4 lo)\n",
               "log": "line\n" * 2000}.get(action, "")
        if rc == 255:
            out = ""
        return types.SimpleNamespace(stdout=out, stderr="ssh: connect to host kiln port 22: No route to host",
                                     returncode=rc)

    def step(self, dt=1, **kw):
        self.clk.t += dt
        self.feed.state = st(**kw)
        self.feed.state_time = self.clk.t
        return self.tick()

    def silence(self, dt=31):
        self.clk.t += dt
        return self.tick()

    def tick(self):
        n = len(self.sent)
        self.bot.tick()
        return [m for m, _ in self.sent[n:]]

    def ssh_actions(self):
        return [c[-1] for c in self.calls if c[0] == "ssh"]


# ---------------------------------------------------------------- monitor

def test_not_armed_is_silent():
    h = Harness()
    assert h.silence() == [] and h.silence(1000) == []     # kiln Pi off, no firing
    assert h.step(state="IDLE") == []                       # Pi boots
    assert h.silence() == [] and h.probes == 0              # Pi off again


def test_run_alerts():
    h = Harness()
    out = h.step(state="RUNNING", profile="test-profile", temperature=700, target=700, totaltime=28000)
    assert any("firing started" in m for m in out), out
    assert h.step(state="RUNNING", temperature=700, target=700) == []

    out = h.step(dt=3600, state="RUNNING", temperature=900, target=900, runtime=3600, totaltime=28000)
    assert any("status" in m and "900°C" in m for m in out), out
    assert h.step(state="RUNNING", temperature=900, target=900) == []

    out = h.step(state="RUNNING", temperature=900, target=900, sensor_age=31, sensor_last_error="modbus")
    assert len(out) == 1 and "no temperature reading" in out[0] and "cut after 300" in out[0], out
    assert h.step(state="RUNNING", temperature=900, target=900, sensor_age=45) == []
    out = h.step(state="RUNNING", temperature=900, target=900, sensor_age=0.5, sensor_reconnects=2)
    assert len(out) == 1 and "sensor back" in out[0], out

    out = h.step(state="RUNNING", temperature=900, target=900, last_loop_age=61)
    assert len(out) == 1 and "control loop stalled" in out[0], out
    assert h.step(state="RUNNING", temperature=900, target=900, last_loop_age=120) == []
    out = h.step(state="RUNNING", temperature=900, target=900, last_loop_age=1)
    assert any("running again" in m for m in out), out

    assert h.step(state="RUNNING", temperature=940, target=900) == []
    assert h.step(dt=200, state="RUNNING", temperature=940, target=900) == []
    out = h.step(dt=101, state="RUNNING", temperature=940, target=900)
    assert len(out) == 1 and "ABOVE target" in out[0], out
    assert h.step(state="RUNNING", temperature=940, target=900) == []
    out = h.step(state="RUNNING", temperature=905, target=900)
    assert any("back near target" in m for m in out), out

    out = h.step(state="IDLE", temperature=1180, abort_reason="schedule ended")
    assert any("🏁 firing ended: schedule ended" in m for m in out), out
    assert not h.bot.monitor.armed
    assert h.step(dt=4000, state="IDLE") == []              # no status while idle
    assert h.silence() == []                                # Pi switched off after firing


def test_armed_unreachable_then_run_gone_then_new_run():
    h = Harness()
    h.step(state="RUNNING", profile="p1", temperature=1000, target=1000)
    out = h.silence()
    assert len(out) == 1 and "CRITICAL" in out[0] and "not reachable at all" in out[0], out
    assert h.probes == 1 and h.silence(100) == []           # only once
    assert "unreachable during firing" in h.bot.status_text()

    # Pi rebooted, run did not resume
    out = h.step(state="IDLE", temperature=700)
    assert len(out) == 1 and "firing is gone" in out[0] and "watching stopped" in out[0], out
    assert not h.bot.monitor.armed
    assert h.silence() == []                                # disarmed: no alert
    assert "kiln offline (not firing)" in h.bot.status_text()

    # new run -> re-armed, fresh state
    out = h.step(state="RUNNING", profile="p2", temperature=700, target=700)
    assert any("firing started: p2" in m for m in out), out
    out = h.silence()
    assert "CRITICAL" in out[0]


def test_armed_unreachable_and_back_running():
    h = Harness()
    h.step(state="RUNNING", profile="p1", temperature=1000, target=1000)
    h.silence()
    out = h.step(state="RUNNING", profile="p1", temperature=1000, target=1000)
    assert out == ["✅ kiln controller back, firing still RUNNING: p1"], out
    assert h.bot.monitor.armed


def test_bot_restart_mid_firing():
    h = Harness()
    out = h.step(state="RUNNING", profile="p1", runtime=5000, temperature=1000, target=1000)
    assert any("watching firing in progress" in m for m in out), out


# ---------------------------------------------------------------- buttons / stop

def test_buttons():
    h = Harness()
    h.bot.ask_confirm("stop")
    text, buttons = h.sent[-1]
    assert "Really STOP" in text and buttons[0][1].startswith("stop:") and buttons[1][1].startswith("cancel:")
    token = buttons[0][1].split(":")[1]
    assert h.bot.on_button("stop:deadbeef").startswith("expired")
    h.bot.ask_confirm("stop")
    tok2 = h.sent[-1][1][0][1]
    h.clk.t += 121
    assert h.bot.on_button(tok2).startswith("expired")
    assert h.bot.on_button("cancel:" + token) == "cancelled"
    assert h.bot.on_button("stop:" + token).startswith("expired")
    h.bot.ask_confirm("relays")
    b = h.sent[-1][1][0][1]
    assert h.bot.on_button(b) == "done"
    assert h.ssh_actions() == ["relays"] and h.posts == []
    assert "✅ emergency relay off (GPIO26 lo)" in h.sent[-1][0]


def run_stop(h):
    h.feed.state = st(state="RUNNING", temperature=1000, target=1000)
    h.feed.state_time = h.clk.t
    h.bot.stop_sequence = h.bot.stop_sequence     # run inline
    ktb.threading.Thread = lambda target, args=(), daemon=None: types.SimpleNamespace(start=lambda: None)
    h.bot.stop_sequence()
    return h.sent[-1][0]


def test_stop_happy_path():
    h = Harness()
    rep = run_stop(h)
    assert h.posts[0][1] == {"cmd": "stop", "reason": "telegram"}
    assert h.ssh_actions() == ["relays"]
    assert "✅ API stop" in rep and "✅ emergency relay off (GPIO26 lo)" in rep and "✅ heater off" in rep
    assert "breaker" not in rep
    ssh = [c for c in h.calls if c[0] == "ssh"][0]
    assert ssh[-2:] == ["pi@kiln", "relays"] and "BatchMode=yes" in ssh


def test_stop_dead_api():
    h = Harness("[kiln]\nssh_key = ~/.ssh/k\n")
    h.post_fail = True
    rep = run_stop(h)
    assert h.ssh_actions() == ["relays", "stop"]
    assert "❌ API stop failed" in rep and "✅ kiln-controller service stopped" in rep
    assert "breaker" not in rep
    assert os.path.expanduser("~/.ssh/k") in h.calls[0]


def test_stop_ssh_unreachable():
    h = Harness()
    h.post_fail = True
    h.ssh_rc = {"relays": 255, "stop": 255}
    rep = run_stop(h)
    assert "No route to host" in rep and "switch off the breaker" in rep, rep


def test_stop_followup():
    h = Harness()
    h.feed.state = st(state="IDLE", temperature=1010)
    h.feed.state_time = h.clk.t
    h.bot.stop_followup(1000, delay=0)
    assert "STILL RISING" in h.sent[-1][0]
    h.feed.state_time = h.clk.t
    h.feed.state = st(state="IDLE", temperature=990)
    h.bot.stop_followup(1000, delay=0)
    assert h.sent[-1][0].startswith("✅")


def test_log_trimmed():
    h = Harness()
    text = h.bot.log_text()
    assert len(text) <= ktb.TELEGRAM_MAX and text.startswith("…")


def test_dry_run():
    h = Harness()
    h.bot.dry_run = True
    ok, lines = h.bot.remote("relays")
    assert ok and h.calls == [] and "dry run" in lines[0]


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print(ktb.format_status(st(state="RUNNING", profile="test-profile", temperature=1000.4, target=1040,
          runtime=5000, totaltime=28188, heat_rate=148, target_heat_rate=150, pidstats={"out": 0.93})))
    print("ALL OK")
