# shellcheck shell=bash
# Notes, checklists and calendar: one shared board for the family (boxboard), kept in My files.

say "Notes and calendar"
command -v nginx >/dev/null || die "needs the web module first (sudo ./install.sh web)"
[ -d "$MYFILES_DIR" ] || die "needs My files first (sudo ./install.sh myfiles)"
[ -f "$WWW_DIR/box/notes/index.html" ] || die "the pages are missing: run sudo ./install.sh landing first"
# hidden in My files: the admin page's backup and restore take it along
install -d -m 755 "$MYFILES_DIR/.board"
changed=no
install_if_changed "$HERE/files/boxboard/boxboard.py" /opt/boxboard/boxboard.py 755 && changed=yes
T="$(mktemp)"; render "$HERE/files/boxboard/boxboard.service" "$T"
install_if_changed "$T" /etc/systemd/system/boxboard.service && { changed=yes; systemctl daemon-reload; }; rm -f "$T"
systemctl enable -q boxboard
if [ "$changed" = yes ] || ! systemctl is-active --quiet boxboard; then systemctl restart boxboard; sleep 1; fi
systemctl is-active --quiet boxboard && ok "boxboard on 127.0.0.1:8186 (board in $MYFILES_DIR/.board)" \
  || { journalctl -u boxboard -n 20 --no-pager; die "boxboard didn't start"; }
nginx_snippet "$HERE/files/nginx/boxboard-nginx.conf" boxboard.conf

say "Checks"
s="$(curl -s -m 10 -H "Host: $ADDRESS" http://127.0.0.1/api/board/state || true)"
grep -q '"rev"' <<< "$s" && ok "/api/board/state" || die "/api/board/state answered: $s"
board() { curl -s -m 10 -H "Host: $ADDRESS" -H 'Content-Type: application/json' -d "$2" "http://127.0.0.1/api/board/$1"; }
r="$(board note '{"note":{"kind":"list","title":"install test","items":[{"t":"water","done":false}]}}')"
id="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["note"]["id"])' <<< "$r" 2>/dev/null)" || die "adding a note: $r"
c="$(curl -s -o /dev/null -w '%{http_code}' -m 10 -H "Host: $ADDRESS" -H 'Content-Type: application/json' \
      -d "{\"note\":{\"id\":\"$id\",\"kind\":\"list\",\"title\":\"x\",\"items\":[]},\"base\":1}" http://127.0.0.1/api/board/note)"
[ "$c" = 409 ] && ok "a change made from an older copy is refused (409)" || die "a stale change answered $c"
board note/delete "{\"id\":\"$id\"}" | grep -q '"ok": true' && ok "add, check and delete a note" || die "deleting the test note failed"
r="$(board event '{"event":{"title":"install test","date":"2026-01-01","repeat":"yearly"}}')"
id="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["event"]["id"])' <<< "$r" 2>/dev/null)" || die "adding an event: $r"
board event/delete "{\"id\":\"$id\"}" | grep -q '"ok": true' && ok "add and delete a calendar event" || die "deleting the test event failed"
c="$(curl -s -o /dev/null -w '%{http_code}' -m 10 -H "Host: $ADDRESS" -d '{}' http://127.0.0.1/api/board/note)"
[ "$c" = 415 ] && ok "only JSON requests change the board" || die "a form post answered $c"
[ "$(http_code /box/notes/)" = 200 ] && [ "$(http_code /box/calendar/)" = 200 ] && ok "/box/notes/ and /box/calendar/ pages" \
  || die "the Notes or Calendar page is not answering 200"
part_installed notes
part_installed calendar
doctor_check notes "service boxboard Notes and calendar" "http /api/board/state boxboard Notes and calendar"
