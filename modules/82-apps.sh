# shellcheck shell=bash
# App store: installers for Android, Windows and Linux to download from the box. The owner adds
# them on the admin page (Content, Apps) or copies them into the three folders.

say "App store"
command -v nginx >/dev/null || die "needs the web module first (sudo ./install.sh web)"
[ -f "$WWW_DIR/box/apps/index.html" ] || die "the page is missing: run sudo ./install.sh landing first"
APPS="$CONTENT_DIR/apps"
content_folder "$APPS"
for s in android windows linux; do content_folder "$APPS/$s"; done
ok "folders: $APPS/{android,windows,linux}"
nginx_snippet "$HERE/files/nginx/apps-nginx.conf" apps.conf
part_installed apps

# --- Android apps fetched from their makers' own GitHub releases (needs internet) ------------------
# A failed download only warns: the store works without them. To retry: sudo ./install.sh apps
. "$HERE/versions.lock"
# app_fetch NAME VERSION URL SHA256 : save as android/NAME-VERSION.apk once the hash matches; older
# android/NAME-*.apk files (earlier versions of the same app) are removed after that.
app_fetch() {
  local name="$1" ver="$2" url="$3" sum="$4" dest="$APPS/android/$1-$2.apk" f
  if [ -s "$dest" ] && [ "$(sha256sum < "$dest" | cut -d' ' -f1)" = "$sum" ]; then
    ok "$name $ver (already there)"; return 0
  fi
  info "downloading $name $ver..."
  if runuser -u "$OWNER" -- curl -fsSL --retry 3 --connect-timeout 20 -o "$dest.part" "$url" \
     && [ "$(sha256sum < "$dest.part" | cut -d' ' -f1)" = "$sum" ]; then
    mv "$dest.part" "$dest"; chmod 664 "$dest"
    for f in "$APPS/android/$name"-*.apk; do [ "$f" = "$dest" ] || rm -f "$f"; done
    ok "$name $ver"
  else
    rm -f "$dest.part"
    warn "couldn't download $name $ver (no internet, or the file didn't match its checksum): $url"
  fi
}
app_fetch Jellyfin "$JELLYFIN_ANDROID_VERSION" "$JELLYFIN_ANDROID_URL" "$JELLYFIN_ANDROID_SHA256"
# Fieldmap: the latest release; its checksum is the .sha256 file next to the .apk.
rel="$(curl -fsSL -m 20 "https://api.github.com/repos/$FIELDMAP_APP_REPO/releases/latest" 2>/dev/null || true)"
fm="$(python3 -I -c '
import json, sys
try:
    d = json.load(sys.stdin)
    a = {x["name"]: x["browser_download_url"] for x in d["assets"]}
    n = next(k for k in a if k.endswith(".apk") and k + ".sha256" in a)
    print(d["tag_name"].lstrip("v"), a[n], a[n + ".sha256"])
except Exception:
    pass
' <<< "$rel")"
if [ -n "$fm" ]; then
  read -r fm_ver fm_url fm_sum_url <<< "$fm"
  fm_sum="$(curl -fsSL --retry 3 -m 20 "$fm_sum_url" 2>/dev/null | cut -d' ' -f1 | head -1 || true)"
  if [[ "$fm_sum" =~ ^[0-9a-f]{64}$ ]]; then
    app_fetch Fieldmap "$fm_ver" "$fm_url" "$fm_sum"
  else
    warn "couldn't read the Fieldmap app's checksum file: the Fieldmap app was not added"
  fi
else
  warn "couldn't find the latest Fieldmap app release (no internet?): the Fieldmap app was not added"
fi

say "Checks"
[ "$(http_code /box/apps/)" = 200 ] && ok "/box/apps/ page" || die "/box/apps/ not answering 200"
s="$(curl -s -m 10 -H "Host: $ADDRESS" http://127.0.0.1/api/apps || true)"
grep -q '"sections"' <<< "$s" && ok "/api/apps lists the apps" || die "/api/apps answered: $s (boxd from the landing part up to date?)"
T="$APPS/android/.install-test.apk"; echo test > "$T"
t="$(curl -s -o /dev/null -m 10 -w '%{http_code} %{content_type}' -H "Host: $ADDRESS" "http://127.0.0.1/apps/files/android/.install-test.apk" || true)"
rm -f "$T"
[ "$t" = "200 application/vnd.android.package-archive" ] && ok "an .apk downloads as an Android app" || die "an .apk download answered: $t"
[ "$(http_code /apps/files/android/)" != 200 ] && ok "no folder listings" || die "/apps/files/android/ lists the folder"
n=$(find "$APPS" -type f ! -name '.*' | wc -l)
ok "$n app file(s); add them on the admin page or copy them to $APPS/<android|windows|linux>/"
doctor_check apps "http /box/apps/ nginx App store" "http /api/apps boxd App store"
