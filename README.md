# EmergencyBox

An offline information box for a family: a Wi-Fi hotspot with a library (Wikipedia and more),
books, movies, maps, games, printing, file storage, an office suite for documents and
spreadsheets, and shared notes and a calendar, all reachable from any phone or laptop that joins
its Wi-Fi. No internet needed once it's installed.

People who only use the box: see the [user guide](user-guide.md).

## What you need

- A Raspberry Pi 4 or 5 (4 GB RAM or more) with an SSD, or a 64-bit PC or laptop
- Raspberry Pi OS Lite 64-bit (Debian 13), or Debian/Ubuntu on a PC
- Internet over Ethernet during the install (the Wi-Fi becomes the box's hotspot)

## Install

```bash
sudo apt update && sudo apt install -y git        # Raspberry Pi OS Lite comes without git
git clone https://github.com/Sentinel6Systems/emergencybox-installer.git emergencybox && cd emergencybox
cp box.conf.default box.conf && nano box.conf   # optional: name, Wi-Fi, map area, time zone
sudo ./install.sh
sudo reboot                                       # if the installer says a restart is needed
```

Everything installs on the system disk. Each part checks itself at the end; if one stops, it
says what to fix and which command to run again. Running `sudo ./install.sh` again is always
safe and changes nothing that is already right.

When it's done, join the box's Wi-Fi (default `EmergencyBox` / `stayready`) and open
`http://box.lan`. The box's own address is shown next to it (each box picks its own
`10.x.x.1` address on the first install).

## Accounts

The same two logins everywhere. They are generic on purpose; change them on the admin page.

| Login | Default password | For |
|---|---|---|
| `admin` | `keepready` | Admin page, Jellyfin and Calibre-Web administration |
| `user` | `stayready` | Everyone else (Jellyfin) |

## Adding content (last step)

The box starts empty: every card says "Nothing added yet", except Maps, which starts with a
world map down to about county level (zoom 0-8, downloaded during the install). Add what you
want, either on the admin page (`http://box.lan/box/admin/`) or by copying files as `admin`
over SSH. No sudo is needed to copy into these folders:

| What | Where |
|---|---|
| Library (`.zim` files from library.kiwix.org) | `/srv/box/content/zims/` (picked up by itself) |
| Movies and shows | One folder per movie or show: `/srv/box/content/media/<library>/<Title>/` (see below) |
| Game ROMs | `/srv/box/content/games/roms/<system>/` (box art: see below) |
| Apps (App store) | `/srv/box/content/apps/android/`, `.../windows/`, `.../linux/` (see below) |
| Books | Sign in to Calibre-Web (`/books/`) as admin and use Upload |
| Maps for your area | Build them on the Map Builder (`http://box.lan/mapadmin/`; tick Include World Overview), or copy `.mbtiles` files into `/opt/fieldmap-server/data/` and run `sudo ./install.sh maps` |

Keep each movie in its own folder, with its subtitles and poster named so Jellyfin finds them:
`movies/Planet Earth (2006)/Planet Earth (2006).mp4`, `Planet Earth (2006).en.srt` and `poster.jpg`.
The admin page does this naming for you. A show keeps its episodes' names in the show's folder
(`shows/<Show>/Show.S01E01.mp4`). New files are picked up within a minute, except the first
movie in an empty library: Jellyfin only watches a library after a scan has found something in
it. The admin page starts that scan by itself; after copying over SSH, start it from Jellyfin's
dashboard (Libraries, Scan All Libraries).

The App store (`http://box.lan/box/apps/`) offers installers to download: `.apk` for Android;
`.exe`, `.msi`, `.msix`, `.appx` or `.zip` for Windows; `.deb`, `.rpm`, `.AppImage`, `.flatpak`,
`.whl`, `.tar.gz` or `.tar.xz` for Linux. Put the version in the file name (`Fieldmap-0.2.7.apk`) and the
page shows it, with the size and the file's SHA-256 so people can check it. A visitor sees their
own kind of device first. Get the installers from the makers' own sites. Two Android apps come
that way by themselves when the box has internet: Jellyfin (the libre build, version pinned in
`versions.lock`) and the Fieldmap app (the latest release, checked against the `.sha256` file
published with it). `sudo ./install.sh apps` fetches them again or updates Fieldmap. Each app has a one-line
description under its name: the box has its own for common apps (Brave, VLC, LibreOffice,
Meshtastic and others), and the admin page (Content, Apps, Descriptions) sets or changes any of them.

Games get small box art by themselves: when the box has internet it fetches a cover for each new
game from the libretro-thumbnails collection on GitHub (within the hour, or at once with
`sudo ./install.sh games`). That works when the ROM has its usual No-Intro name, like
`Aladdin (USA).md`. For any other game, put a picture with the same name next to it
(`Aladdin (USA).png`, also `.jpg` or `.webp`); your own picture always wins.

For example, from another computer:

```bash
rsync -av --progress my-zims/ admin@box.lan:/srv/box/content/zims/
```

## Battery (PiSugar)

If the box shows **ON BATTERY**, plug it into wall power.

Two PiSugar boards work. The box can't tell them apart by itself, so pick yours on the admin page
(Battery) or with `PISUGAR` in `box.conf`. On battery, the home page shows a banner, and the box
shuts down cleanly before the battery runs flat. With the board's auto-start on, the box starts
again by itself when wall power returns.

| | PiSugar S Plus | PiSugar 3 / 3 Plus |
|---|---|---|
| `PISUGAR` | `splus` | `3` |
| Talks to the Pi over | GPIO 3 (low = wall power, high = battery) | I2C (bus 1, address 0x57) |
| I2C | must stay **off** (it takes GPIO 3) | must be **on**: the installer turns it on and off |
| Charge level | none (no battery gauge) | shown on the home page |
| Clean shutdown | after 2 hours on battery (`BATTERY_SHUTDOWN_MIN=120`) | at 15 % charge (`BATTERY_SHUTDOWN_PCT=15`) |

- A full 5000 mAh battery (S Plus, 3 Plus) runs a busy Pi 4 with an SSD for about 2 to 3 hours
  (about 6 W). For an S Plus with an old or not-full battery, pick a shorter time.
- PiSugar 3: after the clean shutdown starts, the board cuts its power about 3 minutes later, so it
  is really off and starts the box again when wall power returns. If the board doesn't take that
  setting, the box still shuts down cleanly.
- Settings: `/etc/emergencybox/power.conf`, read every few seconds, so a change needs no
  reinstall. The admin page writes the same lines; changing the board there runs the installer's
  `landing` part. Switching between the S Plus and the PiSugar 3 turns I2C on or off: restart the
  box if the home page then shows no power source.
- `PISUGAR="auto"` finds an S Plus when GPIO 3 reads wall power during the install (install while
  on wall power), and a PiSugar 3 only when I2C is already on. Without a board, GPIO 3 reads high
  and would look like battery, so `auto` leaves the watch off.
- The PiSugar 3 needs no PiSugar software. If `pisugar-server` is installed too, both read the board.

## Self repair

The box is meant to run with nobody looking after it, so it fixes the common failures by itself:

- **Services**: the self-check (`box-doctor`) runs 2 minutes after boot and every 15 minutes, and
  restarts any service that is down.
- **The drive**: if the USB drive drops out (a short power dip, or the USB link resets), whatever is
  already in memory keeps running but nothing can read the drive: no pages, no Wi-Fi addresses, no
  SSH. boxd's guard dog writes a small file every 15 seconds. When that fails or hangs for 2 minutes,
  it restarts the box through the kernel (sysrq), which needs nothing from the drive, and the drive
  is found again at boot.
- **A hung system**: the Pi's hardware watchdog (systemd `RuntimeWatchdogSec=1min`) restarts the box
  if the kernel or systemd stops, and forces a restart that hangs after 2 minutes.

To stop a restart loop, the guard dog waits until the box has been up 5 minutes, and longer after
each restart in the last 12 hours: 10, 30, 60, then 120 minutes. More than 2 restarts in 12 hours put
a warning on the home page; check the drive's cable and the power supply. At each start the guard dog
also records how the last run ended: a clean shutdown, its own restart, a restart without a clean
shutdown, or a power cut. Its log is `/var/log/emergencybox-guard/guard.log`, also shown on the admin
page (Self repair).

## Parts

`sudo ./install.sh --list` shows them. One part at a time: `sudo ./install.sh library`.

## Office, notes and calendar

- **Office** (`office` part): documents and spreadsheets in the browser, with Collabora Online
  (CODE edition, from collaboraoffice.com). Tap a document in My files to open it, or use New
  document / New spreadsheet there. It saves in ODF (`.odt`, `.ods`). A Word or Excel file
  (`.doc`, `.docx`, `.rtf`, `.xls`, `.xlsx`) opens as an ODF copy next to it; the original stays
  as it was. It needs 2 GB of memory or more and about 2 GB of disk; one open document takes
  200-400 MB on a Pi. The CODE edition allows up to 10 documents open at once. Spell check is
  English; add other languages with `OFFICE_DICTIONARIES` in box.conf (e.g. `"en es"`).
- **Notes and Calendar** (`notes` part): one shared board for everyone on the box's Wi-Fi, no
  sign-in. Notes, checklists (tick items right on the card) and a month calendar with repeating
  events. It is kept in My files (hidden folder `.board`), so the admin page's backup to USB
  includes it.

## Ports

| Port | Service |
|---|---|
| 80 | nginx (every page) |
| 631 | Printing (CUPS) |
| 8083, 8096, 8181-8186 | Calibre-Web, Jellyfin, box services (127.0.0.1 only) |
| 9980 | Office (Collabora Online, 127.0.0.1 only) |
| 8080, 8091-8093, 17777 | fieldmap-server (127.0.0.1 only) |

## License

GPL-3.0 (`LICENSE`). Bundled third-party files and their licenses: `THIRD-PARTY.md`.
