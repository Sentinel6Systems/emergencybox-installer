# shellcheck shell=bash
# Landing page, Library and Books pages, and boxd (stats, devices, parts, restart, turn off).

WEB="$WWW_DIR/box"
command -v nginx >/dev/null || die "needs the web module first (sudo ./install.sh web)"
BACKUPS=/var/lib/emergencybox/page-backups

say "Landing page"
NEW="$(mktemp -d)"
render_tree "$HERE/files/www/box" "$NEW"
if [ -d "$WEB" ] && diff -rq "$NEW" "$WEB" >/dev/null 2>&1; then
  ok "pages in $WEB already up to date"
else
  if [ -f "$WEB/assets/box.js" ]; then        # a real landing page is there (not the placeholder)
    install -d -m 700 "$BACKUPS"
    BK="$BACKUPS/box-www-$(date +%F-%H%M%S).tar.gz"
    tar czf "$BK" -C "$(dirname "$WEB")" "$(basename "$WEB")"
    ls -1t "$BACKUPS"/box-www-*.tar.gz 2>/dev/null | tail -n +6 | xargs -r rm -f   # keep the last 5
    ok "backup of the previous pages: $BK"
  fi
  rm -rf "$WEB.new"; cp -a "$NEW" "$WEB.new"
  chmod -R u=rwX,go=rX "$WEB.new"
  rm -rf "$WEB.old"; [ -d "$WEB" ] && mv "$WEB" "$WEB.old"
  mv "$WEB.new" "$WEB"; rm -rf "$WEB.old"
  ok "pages installed in $WEB (maps open at $MAP_LAT, $MAP_LON, zoom $MAP_ZOOM)"
fi
rm -rf "$NEW"

say "boxd (live stats, connected devices, parts, restart and turn off)"
changed=no
install_if_changed "$HERE/files/boxd/boxd.py" /opt/boxd/boxd.py 755 && changed=yes
export HOTSPOT_IF="${HOTSPOT_IF:-$(. "$BOX_ETC/network.env" 2>/dev/null; echo "${HOTSPOT_IF:-wlan0}")}"
T="$(mktemp)"; render "$HERE/files/boxd/boxd.service" "$T"
install_if_changed "$T" /etc/systemd/system/boxd.service && { changed=yes; systemctl daemon-reload; }; rm -f "$T"
systemctl enable -q boxd
if [ "$changed" = yes ] || ! systemctl is-active --quiet boxd; then systemctl restart boxd; sleep 2; fi
systemctl is-active --quiet boxd && ok "boxd running on 127.0.0.1:8181 (hotspot $HOTSPOT_IF)" || die "boxd didn't start: journalctl -u boxd -n 30"
nginx_snippet "$HERE/files/nginx/boxd-nginx.conf" boxd.conf

say "Self repair (guard dog and hardware watchdog)"
# boxd's guard dog restarts the box when its drive stops answering, with a cool-down so it can't loop.
# The Pi's hardware watchdog restarts it when the kernel or systemd hangs, and forces a restart that hangs.
if [ -e /dev/watchdog ]; then
  T="$(mktemp)"; printf '[Manager]\nRuntimeWatchdogSec=1min\nRebootWatchdogSec=2min\n' > "$T"
  install_if_changed "$T" /etc/systemd/system.conf.d/emergencybox-watchdog.conf && systemctl daemon-reexec; rm -f "$T"
  w="$(systemctl show -p RuntimeWatchdogUSec --value)"
  if [ -n "$w" ] && [ "$w" != 0 ] && [ "$w" != infinity ]; then ok "hardware watchdog on ($w; a restart that hangs is forced after 2 min)"
  else warn "hardware watchdog: systemd says '$w'"; fi
else
  info "no hardware watchdog (/dev/watchdog): not a Pi?"
fi
s="$(curl -s -m 5 http://127.0.0.1:8181/api/guard || true)"
grep -q '"restarts_12h"' <<< "$s" && ok "guard dog watching the drive; log: /var/log/emergencybox-guard/guard.log" || die "guard dog not answering: $s"

say "Power source (PiSugar battery board)"
# S Plus: GPIO 3 reads low on wall power, high on battery; I2C must stay off (it would take the pin).
# PiSugar 3 / 3 Plus: talks over I2C (bus 1, 0x57), so I2C must be on. Neither says which it is: the
# owner picks it (box.conf PISUGAR, or the admin page). "auto" finds an S Plus on wall power, and a
# PiSugar 3 only when I2C is already on.
PCONF="$BOX_ETC/power.conf"
CFG=/boot/firmware/config.txt
I2C_MARK="# EmergencyBox: I2C for the PiSugar 3 battery board (the installer adds and removes the next line)"
on_pi() { grep -qa "Raspberry Pi" /proc/device-tree/model 2>/dev/null; }
pisugar="$PISUGAR"
if [ "$pisugar" = auto ]; then
  if [ -f "$PCONF" ]; then pisugar="$(sed -n 's/^PISUGAR=//p' "$PCONF")"            # decided on an earlier run
  elif on_pi && [ -e /dev/i2c-1 ] && python3 /opt/boxd/boxd.py --probe-pisugar3 >/dev/null; then pisugar=3
  elif command -v pinctrl >/dev/null && pinctrl get 3 | grep -Eq '^ *3: *ip .*\| *lo'; then pisugar=splus
  else pisugar=no; fi
fi
[ "$pisugar" = yes ] && pisugar=splus                  # "yes" is from before the PiSugar 3
# A file from before the admin page's Battery setting: new comments, and the old 90-minute default
# becomes the new 120 (any other time the owner set stays)
if [ -f "$PCONF" ] && ! grep -q 'admin page' "$PCONF"; then
  minutes="$(sed -n 's/^BATTERY_SHUTDOWN_MIN=//p' "$PCONF")"
  [ "$minutes" = 90 ] && minutes=120
  rm -f "$PCONF"
fi
if [ ! -f "$PCONF" ]; then
  cat > "$PCONF" <<EOF
# Read by boxd every few seconds: changes need no reinstall. The admin page (Battery) sets these.
# PISUGAR: splus (PiSugar S Plus, GPIO 3), 3 (PiSugar 3 or 3 Plus, I2C), or no.
PISUGAR=$pisugar
# S Plus (no charge level): clean shutdown after this many minutes on battery (0 = never). A full
# 5000 mAh battery runs a busy Pi 4 with an SSD about 2-3 hours.
# The PiSugar starts the box again when wall power comes back (its auto-start switch must be ON).
BATTERY_SHUTDOWN_MIN=${minutes:-120}
EOF
  ok "power settings: $PCONF (PISUGAR=$pisugar)"
elif ! grep -qx "PISUGAR=$pisugar" "$PCONF"; then
  sed -i "s/^PISUGAR=.*/PISUGAR=$pisugar/" "$PCONF"; ok "power settings: PISUGAR=$pisugar (from box.conf)"
  board_changed=yes
else ok "power settings: $PCONF (unchanged)"; fi
if ! grep -q '^BATTERY_SHUTDOWN_PCT=' "$PCONF"; then
  cat >> "$PCONF" <<'EOF'
# PiSugar 3 / 3 Plus: clean shutdown when the charge falls to this % (0 = never). It cuts its power
# about 3 minutes later and starts the box again when wall power comes back.
BATTERY_SHUTDOWN_PCT=15
EOF
fi
if [ "$pisugar" = 3 ]; then
  on_pi && [ -f "$CFG" ] || die "PISUGAR=3 is for a Raspberry Pi with a PiSugar 3 (no $CFG here)"
  if ! grep -Eq '^[[:space:]]*dtparam=i2c_arm=on' "$CFG"; then
    printf '\n[all]\n%s\ndtparam=i2c_arm=on\n' "$I2C_MARK" >> "$CFG"; ok "I2C turned on in $CFG"
  fi
  echo i2c-dev > /etc/modules-load.d/emergencybox-i2c.conf
  modprobe i2c-dev 2>/dev/null || true
  [ -e /dev/i2c-1 ] || { dtparam i2c_arm=on 2>/dev/null; sleep 1; }   # now, not only after a restart
  if out="$(python3 /opt/boxd/boxd.py --probe-pisugar3 2>&1)"; then ok "PiSugar 3 answers: $out"
  else warn "the PiSugar 3 doesn't answer ($out). Restart the box; if it still doesn't, check the board is on the Pi's pins"; fi
else
  if [ -f "$CFG" ] && grep -qxF "$I2C_MARK" "$CFG"; then          # only the I2C line this installer added
    python3 - "$CFG" "$I2C_MARK" <<'PY'
import sys
p, mark = sys.argv[1], sys.argv[2]
s = open(p).read()
added = f"\n[all]\n{mark}\ndtparam=i2c_arm=on\n"      # exactly what was added above
if added in s:
    s = s.replace(added, "")
else:                                                    # edited since: drop the mark and the line after it
    lines = s.splitlines(True)
    i = [l.rstrip("\n") for l in lines].index(mark)
    s = "".join(lines[:i] + lines[i + 2:])
open(p + ".tmp", "w").write(s)
PY
    mv "$CFG.tmp" "$CFG"
    rm -f /etc/modules-load.d/emergencybox-i2c.conf
    command -v pinctrl >/dev/null && pinctrl set 2 ip pu && pinctrl set 3 ip pu   # the pins back to plain inputs, now
    ok "I2C turned off again in $CFG (PiSugar 3 no longer chosen)"
  fi
  if [ "$pisugar" = splus ]; then
    command -v pinctrl >/dev/null || die "PISUGAR=splus needs pinctrl (Raspberry Pi OS): sudo apt install raspi-utils-core"
    if grep -Eq '^[[:space:]]*dtparam=i2c_arm=on' "$CFG" 2>/dev/null; then
      warn "I2C is on in $CFG: it takes GPIO 3, so the S Plus power source shows as unknown"
    fi
  fi
fi

say "Checks"
[ "$(http_code /box/)" = 200 ] && ok "/box/ landing page" || die "/box/ is not answering 200"
grep -q 'id="grid"' <(curl -s -H "Host: $ADDRESS" http://127.0.0.1/box/) && ok "/box/ is the landing page, not the placeholder" || die "/box/ still shows the placeholder"
[ "$(http_code /api/stats)" = 200 ] && ok "/api/stats" || die "/api/stats is not answering 200"
curl -s -H "Host: $ADDRESS" http://127.0.0.1/api/parts | grep -q '"parts"' && ok "/api/parts" || die "/api/parts is not answering"
[ "${board_changed:-}" = yes ] && sleep 8    # boxd reads the new board within 2 s, its source 6 s later
for _ in 1 2 3 4 5 6 7 8 9 10; do     # the source settles about 6 s after boxd starts
  src="$(curl -s -H "Host: $ADDRESS" http://127.0.0.1/api/power | python3 -c 'import json,sys; print(json.load(sys.stdin)["source"])' 2>/dev/null)"
  [ "$pisugar" != no ] && [ "$src" = unknown ] || break; sleep 1
done
[ -n "$src" ] || die "/api/power is not answering"
if [ "$pisugar" = splus ] && [ "$src" = unknown ]; then warn "/api/power: power source unknown (can't read GPIO 3; is I2C on?)"
elif [ "$pisugar" = 3 ] && [ "$src" = unknown ]; then warn "/api/power: power source unknown (the PiSugar 3 doesn't answer yet; restart the box)"
else ok "/api/power (power source: $src)"; fi
doctor_check landing "service boxd Landing page helper" "http /api/stats boxd Live stats"
