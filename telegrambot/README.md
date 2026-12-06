# kiln-telegrambot

A Telegram watchdog for the kiln controller. It runs on a **separate, always-on machine** (home server, NAS, another Pi), not on the kiln Pi. That way it also notices when the kiln Pi dies, reboots or drops off the network.

- It follows the controller through the websocket `http://kiln:8081/status`.
- It is **armed only while a firing runs**. A kiln Pi that is simply switched off doesn't cause alerts.
- **Alerts:**
  - 🔴 controller unreachable during a firing, with a diagnosis: Pi still answers ping/ssh (controller crashed or hung), or Pi gone (power or network);
  - 🔴 the oven control loop has stalled;
  - ⚠️ no temperature reading (heating gets cut after 300 s);
  - 🔥 more than 25° above target for over 5 min (stuck relay?);
  - ▶️ firing started, 🏁 firing ended, ⚠️ firing aborted, each with the reason;
  - when the controller comes back without the run, it reports that and stops watching until the next run.
- **Status** messages every hour while firing.
- **Commands:**
  - `/status`
  - `/log`: the last 30 journal lines from the Pi
  - `/stop`: shows a confirm button, then runs the STOP sequence below
  - `/relays_off`: shows a confirm button, then only switches the relays off
  - `/help`

**STOP sequence:**
1. `POST /api {"cmd":"stop"}`.
2. **Always:** `ssh pi@kiln relays`. This drives the emergency relay and heater GPIOs low with `pinctrl` and reads them back.
3. If the API stop failed: `ssh pi@kiln stop`, which runs `systemctl stop kiln-controller` and switches the relays off again.
4. 60 s later, a temperature-trend check.

The ssh key can only run `pi/kiln-emergency-stop.sh`, because it's a forced command in `authorized_keys`.

## Setup

### 1. Telegram bot and chat ID
1. In Telegram, message **@BotFather** with `/newbot`, pick a name and a username ending in `bot`, and copy the **token**.
2. Open your new bot and press **Start**, then send it any message.
3. Get your **chat ID** in one of two ways:
   - message **@userinfobot**, or
   - open `https://api.telegram.org/bot<TOKEN>/getUpdates` and look for `"chat":{"id":…}`.

### 2. Watcher machine
```bash
git clone <this repo> ~/kiln-controller
cd ~/kiln-controller/telegrambot
python3 -m venv venv
venv/bin/pip install -r requirements.txt

cp kiln-telegrambot.conf.example ~/.kiln_controller
chmod 600 ~/.kiln_controller
nano ~/.kiln_controller          # token, chat_id, url, ssh

ssh-keygen -t ed25519 -f ~/.ssh/kiln_emergency -N '' -C kiln-telegrambot
cat ~/.ssh/kiln_emergency.pub    # -> step 3
```

### 3. Kiln Pi
Append one line to `/home/pi/.ssh/authorized_keys`, following `pi/authorized_keys.example`:
```
command="/home/pi/kiln-controller/telegrambot/pi/kiln-emergency-stop.sh",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding ssh-ed25519 AAAA… kiln-telegrambot
```
The script uses `sudo -n` for `pinctrl`, `systemctl` and `journalctl`. On Raspberry Pi OS the `pi` user has passwordless sudo. If yours doesn't, add this with `sudo visudo -f /etc/sudoers.d/kiln-telegrambot`:
```
pi ALL=(root) NOPASSWD: /usr/bin/pinctrl, /usr/bin/systemctl stop kiln-controller, /usr/bin/journalctl -u kiln-controller *
```
Keep the pin numbers at the top of `kiln-emergency-stop.sh` in sync with `gpio_emergency`, `gpio_heat` and `gpio_heat_invert` in `config.py`.

### 4. Test from the watcher (with the kiln cold)
```bash
ssh -i ~/.ssh/kiln_emergency pi@kiln log      # journal lines
ssh -i ~/.ssh/kiln_emergency pi@kiln relays   # OK emergency relay off (GPIO26 lo) ...
ssh -i ~/.ssh/kiln_emergency pi@kiln bash     # must be refused: FAIL unknown action
venv/bin/python kiln-telegrambot.py --dry-run # ssh only logged; Ctrl-C to quit
```

### 5. Run as a service (systemd user unit)
```bash
mkdir -p ~/.config/systemd/user
cp kiln-telegrambot.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now kiln-telegrambot
loginctl enable-linger $USER                  # keep running without login
journalctl --user -u kiln-telegrambot -f
```
If the config is missing or incomplete, the bot prints a hint and exits with code 3. The unit doesn't restart-loop on that.

## Configuration
All settings and timeouts are in `~/.kiln_controller` (INI); use `--config PATH` for another file. See `kiln-telegrambot.conf.example` for every key and its default. **Never commit the real file.** It contains the bot token.

## Tests
```bash
cd telegrambot && python3 -m pytest -q test_telegrambot.py
```

## Limits
- The watcher needs internet access to reach Telegram. If the watcher machine itself is down, nobody alerts you.
- The relay switch-off only covers what the GPIOs control. A welded contactor or SSR still needs the breaker or lid switch.
