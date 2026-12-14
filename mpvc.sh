#!/bin/sh
# Linux launcher. Usage: mpvc.sh video|music|manga [mpv args...]
# Group names come from configs/mpv-<group>.toml.

USERHOME="${USERHOME:-$HOME}"
DATA_ROOT="${MPV_DATA_ROOT:-$USERHOME/Usr/Data}"

case "$1" in
'')
	echo "Usage: mpvc.sh <group> [mpv args...]"
	exit 1
	;;
*)
	GROUP="$1"
	;;
esac

case "$GROUP" in
*[/\\]* | .* )
	echo "Invalid config"
	exit 1
	;;
esac

CONFIG_DIR="$DATA_ROOT/mpvc_$GROUP"
if [ ! -d "$CONFIG_DIR" ]; then
	echo "Invalid config: $GROUP ($CONFIG_DIR not found; run just sync)"
	exit 1
fi

shift
mpv --idle --config-dir="$CONFIG_DIR" --force-window --keep-open=yes "$@"
exit 0
