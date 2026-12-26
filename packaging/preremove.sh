# Put the original values back while Horn still exists. State stays if a revert fails.
if /usr/bin/horn reset; then rm -rf /var/lib/horn; fi || true
systemctl disable horn.service 2>/dev/null || true
