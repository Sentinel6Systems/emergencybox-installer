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
