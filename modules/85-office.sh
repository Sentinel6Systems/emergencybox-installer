# shellcheck shell=bash
# Office: documents and spreadsheets in the browser (Collabora Online, CODE edition), on files in
# My files and on USB drives. Saves in ODF (.odt, .ods); a Word or Excel file opens as an ODF copy.

say "Office (Collabora Online)"
command -v nginx >/dev/null || die "needs the web module first (sudo ./install.sh web)"
systemctl is-active --quiet boxfiles || die "needs My files first (sudo ./install.sh myfiles)"
. "$HERE/versions.lock"

if [ "$(ram_mb)" -lt 1800 ]; then
  die "Office needs 2 GB of memory or more; this machine has $(ram_mb) MB. Leave 'office' out of MODULES."
fi
[ "$(free_gb /)" -ge 3 ] || die "Office needs about 2 GB of disk space; only $(free_gb /) GB free"

if ! dpkg -s coolwsd >/dev/null 2>&1; then
  apt_install curl gnupg ca-certificates
  install -d -m 755 /etc/apt/keyrings
  key="$(mktemp)"
  curl -fsSL --retry 2 -o "$key" "$COLLABORA_KEY_URL" \
    || die "Can't reach collaboraoffice.com: Office is installed from there (needs internet on Ethernet)"
  # their key file is binary already; accept it only if it is the key versions.lock names
  fpr="$(gpg --show-keys --with-colons "$key" 2>/dev/null | awk -F: '/^fpr/ {print $10; exit}')"
  [ "$fpr" = "$COLLABORA_SIGNER_FPR" ] || { rm -f "$key"; die "collaboraoffice.com sent a signing key with fingerprint '$fpr', not the one in versions.lock"; }
  install -m 644 "$key" /etc/apt/keyrings/collaboraonline.gpg; rm -f "$key"
  cat > /etc/apt/sources.list.d/collaboraonline.sources <<SRC
Types: deb
URIs: $COLLABORA_REPO
Suites: ./
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/collaboraonline.gpg
SRC
  apt_get update -q >/var/log/emergencybox-apt.log 2>&1 || { tail -20 /var/log/emergencybox-apt.log; die "apt-get update failed (Collabora repository unreachable?)"; }
  cand="$(apt-cache policy coolwsd | sed -n 's/^ *Candidate: //p')"
  case "$cand" in "$COLLABORA_SERIES".*) ;; *) die "Collabora $cand is offered, but versions.lock allows $COLLABORA_SERIES.x; check before changing the pin" ;; esac
  info "downloading Collabora Online (about 400 MB; 5-10 minutes on a Pi)..."
  # Fonts with the same sizes as Word's and Excel's (Calibri, Cambria, Arial, Times), so pages break the same
  apt_install coolwsd code-brand fonts-crosextra-carlito fonts-crosextra-caladea fonts-liberation2 fonts-dejavu-core \
    || die "Couldn't install Collabora Online"
  ok "installed from collaboraoffice.com"
fi
CV="$(dpkg-query -W -f='${Version}' coolwsd)"
case "$CV" in "$COLLABORA_SERIES".*) ;; *) die "Collabora $CV is installed, but versions.lock allows $COLLABORA_SERIES.x" ;; esac
# Spell check: Collabora's own dictionary packages, the exact version of the installed office
changed=no; dicts=no
OV="$(dpkg-query -W -f='${Version}' collaboraoffice)"
for l in $OFFICE_DICTIONARIES; do
  p="collaboraoffice-dict-$l"
  dpkg -s "$p" >/dev/null 2>&1 && continue
  apt-cache show "$p=$OV" >/dev/null 2>&1 || { apt_get update -q >/var/log/emergencybox-apt.log 2>&1 || true; }
  apt-cache show "$p=$OV" >/dev/null 2>&1 || die "No spell check for '$l' (no $p $OV); check OFFICE_DICTIONARIES in box.conf"
  apt_install "$p=$OV" || die "Couldn't install $p"
  dicts=yes
done
[ -n "$OFFICE_DICTIONARIES" ] && ok "spell check: $OFFICE_DICTIONARIES"
# coolwsd needs exactly its own office packages: hold them all together
# (only installed ones: dpkg also knows every package of the repository it has merely seen)
mapfile -t COOL_PKGS < <(dpkg-query -W -f='${db:Status-Abbrev}|${Package}\n' coolwsd code-brand 'collaboraoffice*' 2>/dev/null \
  | awk -F'|' '$1 ~ /^.i/ {print $2}')
apt-mark hold "${COOL_PKGS[@]}" >/dev/null
ok "Collabora Online $CV, held with its ${#COOL_PKGS[@]} packages (no surprise upgrades)"

# Settings: plain HTTP behind the box's nginx, only on 127.0.0.1, files only from boxfiles,
# nothing that calls out to the internet, small on memory.
rc=0; python3 "$HERE/files/office/cool-config.py" /etc/coolwsd/coolwsd.xml || rc=$?
case "$rc" in 0) changed=yes ;; 3) ;; *) die "Couldn't write Collabora's settings (above)" ;; esac
[ "$changed" = yes ] && ok "settings written to /etc/coolwsd/coolwsd.xml" || ok "settings in /etc/coolwsd/coolwsd.xml unchanged"
U="$(mktemp)"
printf '# EmergencyBox\n[Service]\nRestart=on-failure\nRestartSec=5\nMemoryHigh=%dM\nMemoryMax=%dM\n' \
  $(($(ram_mb) * 30 / 100)) $(($(ram_mb) * 40 / 100)) > "$U"
install_if_changed "$U" /etc/systemd/system/coolwsd.service.d/emergencybox.conf && { changed=yes; systemctl daemon-reload; }
rm -f "$U"
systemctl enable -q coolwsd
if [ "$changed" = yes ] || [ "$dicts" = yes ] || ! systemctl is-active --quiet coolwsd; then systemctl restart coolwsd; fi
info "waiting for Collabora to start (up to 2 minutes on a Pi)..."
for _ in $(seq 60); do curl -s -o /dev/null -m 3 http://127.0.0.1:9980/hosting/discovery && break; sleep 2; done
curl -s -o /dev/null -m 5 http://127.0.0.1:9980/hosting/discovery || { journalctl -u coolwsd -n 30 --no-pager; die "Collabora didn't answer on 127.0.0.1:9980"; }
ok "Collabora on 127.0.0.1:9980 (memory cap $(($(ram_mb) * 40 / 100)) MB)"
nginx_snippet "$HERE/files/nginx/office-nginx.conf" office.conf

say "Checks"
d="$(curl -s -m 10 -H "Host: $ADDRESS" http://127.0.0.1/hosting/discovery || true)"
grep -q 'ext="odt"' <<< "$d" && grep -q 'ext="ods"' <<< "$d" && ok "/hosting/discovery offers documents and spreadsheets" \
  || die "/hosting/discovery through nginx: no odt/ods editor offered"
grep -q "http://$ADDRESS/browser/" <<< "$d" && ok "editor address is http://$ADDRESS/browser/ (plain HTTP behind nginx)" \
  || die "Collabora gives the wrong editor address: $(grep -o 'urlsrc="[^"]*"' <<< "$d" | head -1)"
# A test document: new .odt in My files, open it the way the office page does, read and save it
# through the WOPI calls Collabora makes, then a Word copy through Collabora's converter.
NAME="install-test-$$.odt"
r="$(curl -s -m 20 -H "Host: $ADDRESS" -H 'Content-Type: application/json' \
      -d "{\"root\":\"my\",\"path\":\"\",\"name\":\"$NAME\",\"kind\":\"document\"}" http://127.0.0.1/api/files/newdoc || true)"
grep -q '"ok": true' <<< "$r" || die "/api/files/newdoc: $r"
o="$(curl -s -m 20 -H "Host: $ADDRESS" -H 'Content-Type: application/json' \
      -d "{\"root\":\"my\",\"path\":\"$NAME\"}" http://127.0.0.1/api/files/office || true)"
src="$(python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["wopi"] + "?access_token=" + d["token"])' <<< "$o" 2>/dev/null)" \
  || { rm -f "$MYFILES_DIR/$NAME"; die "/api/files/office: $o"; }
info="$(curl -s -m 10 "$src")"
grep -q "\"BaseFileName\": \"$NAME\"" <<< "$info" && grep -q '"UserCanWrite": true' <<< "$info" \
  && ok "WOPI file info for a new document" || { rm -f "$MYFILES_DIR/$NAME"; die "WOPI CheckFileInfo: $info"; }
T="$(mktemp)"; curl -s -m 10 -o "$T" "${src/\?/\/contents?}"
if unzip -p "$T" mimetype 2>/dev/null | grep -qx 'application/vnd.oasis.opendocument.text'; then ok "WOPI GetFile: a real ODF document"
else rm -f "$T" "$MYFILES_DIR/$NAME"; die "WOPI GetFile didn't send the ODF document"; fi
c="$(curl -s -o /dev/null -w '%{http_code}' -m 10 -X POST -H 'X-WOPI-Override: PUT' --data-binary @"$T" "${src/\?/\/contents?}")"
rm -f "$T"
[ "$c" = 200 ] && ok "WOPI PutFile (save)" || { rm -f "$MYFILES_DIR/$NAME"; die "WOPI PutFile answered $c"; }
bad="$(curl -s -o /dev/null -w '%{http_code}' -m 10 "${src%%access_token=*}access_token=wrong")"
[ "$bad" = 401 ] && ok "a wrong access token is refused" || { rm -f "$MYFILES_DIR/$NAME"; die "WOPI with a wrong token answered $bad"; }
rm -f "$MYFILES_DIR/$NAME"
T="$(mktemp --suffix=.odt)"; W="$(mktemp --suffix=.docx)"
python3 "$HERE/files/boxfiles/boxfiles.py" --new-odf document "$T"
c="$(curl -s -o "$W" -w '%{http_code}' -m 120 -F "data=@$T" http://127.0.0.1:9980/cool/convert-to/docx)"
if [ "$c" = 200 ] && unzip -l "$W" 2>/dev/null | grep -q 'word/document.xml'; then ok "the converter answers (an .odt to Word and back is how .doc and .xls open)"
else rm -f "$T" "$W"; die "Collabora's converter answered $c"; fi
rm -f "$T" "$W"
part_installed office
doctor_check office "service coolwsd Office (Collabora)" "http /hosting/discovery coolwsd Office editor"
info "Open a document or spreadsheet in My files, or make one there with New document / New spreadsheet"
