#!/bin/sh
# Older RPM postun scripts remove the new launcher during an upgrade.
[ -x /usr/bin/cinesort-cli ] || install -m 755 /opt/CineSort/resources/cinesort-cli /usr/bin/cinesort-cli
