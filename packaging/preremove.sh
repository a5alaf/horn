# Games would still look for Horn and not start, so take it out of their launchers.
for notes in /home/*/.local/state/horn/launchers.json; do
    [ ! -e "$notes" ] || runuser -u "$(stat -c %U "$notes")" -- env HOME="${notes%/.local/state/*}" /usr/bin/horn reset || true
done
# Put the original values back while Horn still exists. State stays if a revert fails.
if /usr/bin/horn reset; then rm -rf /var/lib/horn; fi || true
systemctl disable --now horn.service horn-auto.service 2>/dev/null || true
