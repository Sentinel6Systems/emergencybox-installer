#!/usr/bin/env python3
"""Sets the box's values in Collabora's coolwsd.xml. Exit 0: the file changed; 3: already set.

Plain HTTP behind the box's nginx, listening only on 127.0.0.1; files only from boxfiles
(127.0.0.1:8182); nothing that calls out to the internet; small on memory.
"""
import os
import sys
import xml.etree.ElementTree as ET

VALUES = {
    "ssl/enable": "false",                      # nginx serves the box over plain HTTP
    "ssl/termination": "false",
    "net/proto": "IPv4",
    "net/listen": "loopback",
    "home_mode/enable": "true",                 # no feedback pop-ups; up to 10 documents at once
    "fetch_update_check": "0",
    "admin_console/enable": "false",
    "num_prespawn_children": "1",
    "memproportion": "60",
    "zotero/enable": "false",                   # online services: nothing to reach from the box
    "help_url": "",                             # online help: hides the Help buttons
    "logging/level": "warning",
}
WOPI_HOST = r"http://127\.0\.0\.1:8182"         # boxfiles, the only place documents come from


def main(path):
    tree = ET.parse(path, ET.XMLParser(target=ET.TreeBuilder(insert_comments=True)))
    root = tree.getroot()
    before = ET.tostring(root)
    for key, val in VALUES.items():
        el = root.find(key)
        if el is None:
            sys.exit(f"{path}: no <{key}> (a newer Collabora? check the settings)")
        el.text = val
    groups = root.find("storage/wopi/alias_groups")
    if groups is None:
        sys.exit(f"{path}: no <storage/wopi/alias_groups>")
    groups.set("mode", "groups")
    for g in groups.findall("group"):
        groups.remove(g)
    g = ET.SubElement(groups, "group")
    h = ET.SubElement(g, "host", {"desc": "EmergencyBox My files (boxfiles)", "allow": "true"})
    h.text = WOPI_HOST
    if ET.tostring(root) == before:
        return 3
    tmp = path + ".new"
    tree.write(tmp, encoding="utf-8", xml_declaration=True)
    st = os.stat(path)
    os.chown(tmp, st.st_uid, st.st_gid)
    os.chmod(tmp, st.st_mode & 0o777)
    os.replace(tmp, path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
