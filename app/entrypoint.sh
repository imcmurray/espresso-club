#!/bin/sh
# Container entrypoint: sh entrypoint.sh COMMAND [ARG...]
#
# Started as root, it gives the data directory to the app user, makes private
# copies of admin.json and phoenix.conf for that user, and replaces itself with
# COMMAND running as uid/gid 10001. Started as any other user, it only runs
# COMMAND.
set -eu

uid=$(id -u)
if [ "$uid" != 0 ]; then
    exec "$@"
fi

data_dir=${ESPRESSO_DATA_DIR:-/data}
private_dir=${ESPRESSO_PRIVATE_DIR:-/run/espresso}
credentials_src=${LNBITS_CREDENTIALS_FILE:-/lnbits-data/admin.json}
phoenixd_src=${PHOENIXD_CONF_FILE:-/phoenixd-data/phoenix.conf}

owner=$(stat -c %u "$data_dir")
if [ "$owner" != 10001 ]; then
    chown -hR 10001:10001 "$data_dir"
fi

mkdir -p "$private_dir"
chmod 700 "$private_dir"
chown 10001:10001 "$private_dir"
# A restarted container still has the last start's copies.
rm -rf "$private_dir/admin.json" "$private_dir/phoenix.conf"

# private_copy SOURCE COPY
private_copy() {
    # The subshell keeps the umask change away from the app.
    (umask 077 && cp "$1" "$2")
    chmod 400 "$2"
    chown 10001:10001 "$2"
}

if [ -e "$credentials_src" ]; then
    private_copy "$credentials_src" "$private_dir/admin.json"
    export LNBITS_CREDENTIALS_FILE="$private_dir/admin.json"
fi
if [ -e "$phoenixd_src" ]; then
    private_copy "$phoenixd_src" "$private_dir/phoenix.conf"
    export PHOENIXD_CONF_FILE="$private_dir/phoenix.conf"
fi

exec setpriv --reuid=10001 --regid=10001 --clear-groups -- "$@"
