#!/bin/bash
# Emergency actions for kiln-telegrambot. Runs ON THE PI.
#
# It is the forced command of the watcher's ssh key (see
# authorized_keys.example), so that key can do nothing but this:
#   relays  emergency relay + heater output off (pinctrl), with readback
#   stop    systemctl stop kiln-controller, then relays
#   log     last lines of the kiln-controller journal
# By hand:  ./kiln-emergency-stop.sh relays
#
# pinctrl writes the GPIO registers directly, so it works while
# kiln-controller.py still holds the pins (lgpio) and even when the
# python venv is broken.

# keep in sync with config.py
EMERGENCY_PIN=26        # gpio_emergency = board.D26
HEAT_PIN=4              # gpio_heat = board.D4
HEAT_OFF=dl             # dl = drive low; use dh if gpio_heat_invert = True
SERVICE=kiln-controller
LOG_LINES=30

if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo -n"; fi

action="${SSH_ORIGINAL_COMMAND:-$1}"
rc=0

pin_off() {   # name pin level
    local name=$1 pin=$2 level=$3 want=lo got
    [ "$level" = dh ] && want=hi
    if ! $SUDO pinctrl set "$pin" op "$level" 2>&1; then
        echo "FAIL $name GPIO$pin: pinctrl set failed"
        rc=1
        return
    fi
    got=$($SUDO pinctrl get "$pin" 2>&1)
    if [[ "$got" == *"| $want"* ]]; then
        echo "OK $name off (GPIO$pin $want)"
    else
        echo "FAIL $name GPIO$pin readback: $got"
        rc=1
    fi
}

relays() {
    pin_off "emergency relay" "$EMERGENCY_PIN" dl
    pin_off "heater" "$HEAT_PIN" "$HEAT_OFF"
}

case "$action" in
    relays)
        relays
        ;;
    stop)
        if $SUDO systemctl stop "$SERVICE" 2>&1; then
            echo "OK $SERVICE service stopped"
        else
            echo "FAIL systemctl stop $SERVICE"
            rc=1
        fi
        relays
        ;;
    log)
        $SUDO journalctl -u "$SERVICE" -n "$LOG_LINES" --no-pager -o short 2>&1 || rc=1
        ;;
    *)
        echo "FAIL unknown action '$action' (allowed: relays, stop, log)"
        exit 2
        ;;
esac
exit $rc
