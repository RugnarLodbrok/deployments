#!/bin/sh
set -eu

interface=awg0
vpn_address=10.66.66.1/24
vpn_mtu=1380
external_interface=eth0
config=/config/server.conf

stop_daemon() {
    kill "$daemon_pid" 2>/dev/null || true
    wait "$daemon_pid" 2>/dev/null || true
}

wait_for_interface() {
    for attempt in 1 2 3 4 5 6 7 8 9 10; do
        if awg show "$interface" >/dev/null 2>&1; then
            return 0
        fi
        if ! kill -0 "$daemon_pid" 2>/dev/null; then
            break
        fi
        sleep 1
    done
    echo "AmneziaWG did not create $interface." >&2
    return 1
}

configure_forwarding() {
    iptables -P FORWARD DROP
    iptables -A FORWARD -i "$interface" -o "$external_interface" -j ACCEPT
    iptables -A FORWARD -i "$external_interface" -o "$interface" \
        -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
    iptables -t nat -A POSTROUTING -s "$vpn_address" -o "$external_interface" -j MASQUERADE
}

if [ ! -s "$config" ]; then
    echo "Run init-server.sh --awg compose before starting the server." >&2
    exit 1
fi

WG_PROCESS_FOREGROUND=1 amneziawg-go --foreground "$interface" &
daemon_pid=$!
trap stop_daemon EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

wait_for_interface
awg setconf "$interface" "$config"
ip address add "$vpn_address" dev "$interface"
configure_forwarding
ip link set dev "$interface" mtu "$vpn_mtu" up

echo "AmneziaWG is ready on $interface."
wait "$daemon_pid"
