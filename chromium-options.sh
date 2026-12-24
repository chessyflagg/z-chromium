# Sourced by Debian's /usr/bin/chromium. Keep the value in a single argv element.
if [ -n "${Z_USER_AGENT:-}" ]; then
    set -- "--user-agent=$Z_USER_AGENT" "$@"
fi
