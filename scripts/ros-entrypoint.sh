#!/bin/bash
set -eo pipefail
source "/opt/ros/${ROS_DISTRO:-humble}/setup.bash"
python3 /app/scripts/configure_dds.py
if [[ $# -eq 0 ]]; then
    echo 'Specify sender.py, receiver.py, video_sender.py or video_receiver.py' >&2
    exit 2
fi
case "$1" in
    sender.py|receiver.py|video_sender.py|video_receiver.py)
        exec python3 "/app/scripts/$1" "${@:2}" ;;
    *) exec "$@" ;;
esac
