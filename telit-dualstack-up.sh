#!/bin/bash

LOG_FILE="/var/log/telit-dualstack.log"
DEV=""
IFACE=""
CID4=""
CID6=""
CURRENT_IPV4=""
CURRENT_IPV6_PREFIX=""
IP4_CHANGED_THIS_PASS=0
IP6_CHANGED_THIS_PASS=0
CURRENT_IPV6_ADDR=""
CURRENT_GW4=""
AUTOCONNECT_SET=0
DISCONNECT_START=0
SOFT_RECOVERED=0
MODEM_MISSING_LOGGED=0
SIM_MISSING_LOGGED=0
SIM_VERIFIED=0
IFACE_INIT_DONE=0
FAIL4=0
FAIL6=0

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S.%3N')] $1" | tee -a "$LOG_FILE"
}

cleanup() {
    log "Service stopping, releasing QMI CIDs..."
    if [ -n "$DEV" ] && [ -e "$DEV" ]; then
        [ -n "$CID4" ] && qmicli -p -d "$DEV" --wds-noop --client-cid="$CID4" >/dev/null 2>&1
        [ -n "$CID6" ] && qmicli -p -d "$DEV" --wds-noop --client-cid="$CID6" >/dev/null 2>&1
    fi
    exit 0
}
trap cleanup SIGTERM SIGINT

detect_modem() {
    for wdm in /dev/cdc-wdm*; do
        [ -e "$wdm" ] || continue
        local iface
        iface=$(qmicli -p -d "$wdm" --get-wwan-iface 2>/dev/null | tr -d '[:space:]')
        if [ -n "$iface" ] && [ -d "/sys/class/net/$iface" ]; then
            DEV="$wdm"
            IFACE="$iface"
            return 0
        fi
    done
    return 1
}

sim_is_present() {
    local out
    out=$(qmicli -p -d "$DEV" --uim-get-card-status 2>/dev/null)
    grep -qi "Card state:[[:space:]]*'present'" <<<"$out"
}

mask_to_cidr() {
    local mask="${1:-255.255.255.0}"
    local cidr=0 octet
    IFS='.' read -ra octets <<<"$mask"
    for octet in "${octets[@]}"; do
        case "$octet" in
            255) cidr=$((cidr + 8)) ;;
            254) cidr=$((cidr + 7)) ;;
            252) cidr=$((cidr + 6)) ;;
            248) cidr=$((cidr + 5)) ;;
            240) cidr=$((cidr + 4)) ;;
            224) cidr=$((cidr + 3)) ;;
            192) cidr=$((cidr + 2)) ;;
            128) cidr=$((cidr + 1)) ;;
        esac
    done
    echo "$cidr"
}

reset_state() {
    if [ -n "$DEV" ]; then
        log "Modem removed ($DEV / $IFACE disconnected). Waiting for modem..."
    fi
    DEV=""
    IFACE=""
    CID4=""
    CID6=""
    CURRENT_IPV4=""
    CURRENT_IPV6_PREFIX=""
    CURRENT_IPV6_ADDR=""
    CURRENT_GW4=""
    AUTOCONNECT_SET=0
    DISCONNECT_START=0
    SOFT_RECOVERED=0
    SIM_MISSING_LOGGED=0
    SIM_VERIFIED=0
    IFACE_INIT_DONE=0
    FAIL4=0
    FAIL6=0
}

allow_firewall() {
    if command -v ip6tables >/dev/null 2>&1; then
        ip6tables -C INPUT -i "$IFACE" -j ACCEPT 2>/dev/null || ip6tables -I INPUT 1 -i "$IFACE" -j ACCEPT
        ip6tables -C OUTPUT -o "$IFACE" -j ACCEPT 2>/dev/null || ip6tables -I OUTPUT 1 -o "$IFACE" -j ACCEPT
        ip6tables -C FORWARD -i "$IFACE" -j ACCEPT 2>/dev/null || ip6tables -I FORWARD 1 -i "$IFACE" -j ACCEPT
        ip6tables -C FORWARD -o "$IFACE" -j ACCEPT 2>/dev/null || ip6tables -I FORWARD 1 -o "$IFACE" -j ACCEPT
    fi
    if command -v iptables >/dev/null 2>&1; then
        iptables -C INPUT -i "$IFACE" -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -i "$IFACE" -j ACCEPT
        iptables -C OUTPUT -o "$IFACE" -j ACCEPT 2>/dev/null || iptables -I OUTPUT 1 -o "$IFACE" -j ACCEPT
        iptables -C FORWARD -i "$IFACE" -j ACCEPT 2>/dev/null || iptables -I FORWARD 1 -i "$IFACE" -j ACCEPT
        iptables -C FORWARD -o "$IFACE" -j ACCEPT 2>/dev/null || iptables -I FORWARD 1 -o "$IFACE" -j ACCEPT
    fi
    if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
        ufw allow in on "$IFACE" >/dev/null 2>&1
        ufw allow out on "$IFACE" >/dev/null 2>&1
    fi
}

apply_dns() {
    resolvectl dns "$IFACE" 8.8.8.8 1.1.1.1 2001:4860:4860::8888 2606:4700:4700::1111 >/dev/null 2>&1
    resolvectl domain "$IFACE" >/dev/null 2>&1
}

verify_ping() {
    local family="$1"
    if [ "$family" = "4" ]; then
        if ping -4 -c 1 -W 3 -I "$IFACE" 8.8.8.8 >/dev/null 2>&1 && ping -4 -c 1 -W 3 -I "$IFACE" google.com >/dev/null 2>&1; then
            log "IPv4 + DNS ping (8.8.8.8 & google.com) on $IFACE: SUCCESS"
        else
            log "IPv4 + DNS ping (8.8.8.8 & google.com) on $IFACE: FAILED"
        fi
    elif [ "$family" = "6" ]; then
        if ping -6 -c 1 -W 3 -I "$IFACE" 2001:4860:4860::8888 >/dev/null 2>&1 && ping -6 -c 1 -W 3 -I "$IFACE" google.com >/dev/null 2>&1; then
            log "IPv6 + DNS ping (2001:4860:4860::8888 & google.com) on $IFACE: SUCCESS"
        else
            log "IPv6 + DNS ping (2001:4860:4860::8888 & google.com) on $IFACE: FAILED"
        fi
    fi
}

route_ipv6_immediate() {
    local prefix="$1"
    ip -6 addr replace "${prefix}::1/64" dev "$IFACE"
    ip -6 route replace default dev "$IFACE" metric 200
    while IFS= read -r old_ip6; do
        [ -n "$old_ip6" ] && ip -6 addr del "$old_ip6" dev "$IFACE" 2>/dev/null || true
    done < <(ip -6 -o addr show dev "$IFACE" scope global | awk '{print $4}' | grep -v "^${prefix}::1/64$" || true)
    allow_firewall
    apply_dns
    CURRENT_IPV6_PREFIX="$prefix"
    CURRENT_IPV6_ADDR="${prefix}::1"
    FAIL6=0
    IP6_CHANGED_THIS_PASS=1
    log "Priority IPv6 routed immediately (no ping wait): ${prefix}::1/64 + DNS on $IFACE"
}

route_ipv4_immediate() {
    local ip4="$1"
    local mask="$2"
    local gw4="$3"
    local cidr4
    cidr4=$(mask_to_cidr "$mask")
    ip -4 addr replace "${ip4}/${cidr4}" dev "$IFACE"
    if [ -n "$gw4" ]; then
        ip -4 route replace default via "$gw4" dev "$IFACE" metric 200 2>/dev/null || ip -4 route replace default dev "$IFACE" metric 200
    else
        ip -4 route replace default dev "$IFACE" metric 200
    fi
    while IFS= read -r old_ip4; do
        [ -n "$old_ip4" ] && ip -4 addr del "$old_ip4" dev "$IFACE" 2>/dev/null || true
    done < <(ip -4 -o addr show dev "$IFACE" scope global | awk '{print $4}' | grep -v "^${ip4}/${cidr4}$" || true)
    allow_firewall
    apply_dns
    CURRENT_IPV4="$ip4"
    CURRENT_GW4="$gw4"
    FAIL4=0
    IP4_CHANGED_THIS_PASS=1
    log "Immediate IPv4 routed (no ping wait): ${ip4}/${cidr4} (gw: ${gw4:-none}) + DNS on $IFACE"
}

if systemctl is-active --quiet ModemManager.service; then
    systemctl stop ModemManager.service >/dev/null 2>&1
    log "Stopped ModemManager.service at startup"
fi

log "=== Telit Dual-Stack Manager Started (Fast IP Change + 3-Ping Fallback) ==="

while true; do
    IP4_CHANGED_THIS_PASS=0
    IP6_CHANGED_THIS_PASS=0

    if [ -z "$DEV" ] || [ ! -e "$DEV" ] || [ -z "$IFACE" ] || [ ! -d "/sys/class/net/$IFACE" ]; then
        reset_state
        if ! detect_modem; then
            if [ "$MODEM_MISSING_LOGGED" -eq 0 ]; then
                log "No modem / /dev/cdc-wdm* port detected. Waiting..."
                MODEM_MISSING_LOGGED=1
            fi
            sleep 1
            continue
        fi
        MODEM_MISSING_LOGGED=0
        SIM_MISSING_LOGGED=0
        SIM_VERIFIED=0
        IFACE_INIT_DONE=0
        log "Detected modem control=$DEV iface=$IFACE"
    fi

    if [ "$SIM_VERIFIED" -eq 0 ]; then
        if ! sim_is_present; then
            if [ "$SIM_MISSING_LOGGED" -eq 0 ]; then
                log "No SIM card detected on $DEV ($IFACE). Waiting for SIM card..."
                SIM_MISSING_LOGGED=1
            fi
            sleep 1
            continue
        fi
        if [ "$SIM_MISSING_LOGGED" -eq 1 ]; then
            log "SIM card detected on $DEV ($IFACE). Continuing..."
            SIM_MISSING_LOGGED=0
        fi
        SIM_VERIFIED=1
    fi

    if [ "$IFACE_INIT_DONE" -eq 0 ]; then
        allow_firewall
        if [ "$(cat /sys/class/net/$IFACE/qmi/raw_ip 2>/dev/null)" != "Y" ]; then
            ip link set "$IFACE" down
            echo Y > /sys/class/net/"$IFACE"/qmi/raw_ip
            CURRENT_IPV4=""
            CURRENT_IPV6_PREFIX=""
            log "Set raw_ip=Y on $IFACE"
        fi
        sysctl -w net.ipv6.conf."$IFACE".accept_ra=0 >/dev/null 2>&1
        ip link set "$IFACE" up
        IFACE_INIT_DONE=1
    fi

    if [ "$AUTOCONNECT_SET" -eq 0 ]; then
        qmicli -p -d "$DEV" --wds-modify-profile="3gpp,1,apn=airtelgprs.com,pdp-type=ipv4-or-ipv6" >/dev/null 2>&1
        log "Configured 3GPP profile 1: APN=airtelgprs.com, PDP=ipv4-or-ipv6 on $DEV"
        qmicli -p -d "$DEV" --wds-set-autoconnect-settings=enabled,roaming-allowed >/dev/null 2>&1
        AUTOCONNECT_SET=1
        log "Enabled WDS auto-connect on $DEV"
    fi

    PKT_STATUS=$(qmicli -p -d "$DEV" --wds-get-packet-service-status 2>/dev/null | awk -F"'" '/Connection status:/ {print $2}')

    if [ "$PKT_STATUS" != "connected" ]; then
        SIM_VERIFIED=0
        NOW=$(date +%s)
        if [ "$DISCONNECT_START" -eq 0 ]; then
            DISCONNECT_START=$NOW
            SOFT_RECOVERED=0
            log "Packet service not connected (status: ${PKT_STATUS:-unknown}). Monitoring (60s radio cycle / 300s reset)..."
        fi

        ELAPSED=$((NOW - DISCONNECT_START))

        if [ "$ELAPSED" -ge 60 ] && [ "$SOFT_RECOVERED" -eq 0 ]; then
            log "60s elapsed without packet service. Cycling operating mode offline -> online on $DEV..."
            qmicli -p -d "$DEV" --dms-set-operating-mode=offline >/dev/null 2>&1
            sleep 2
            qmicli -p -d "$DEV" --dms-set-operating-mode=online >/dev/null 2>&1
            qmicli -p -d "$DEV" --wds-set-autoconnect-settings=enabled,roaming-allowed >/dev/null 2>&1
            CID4=""
            CID6=""
            SOFT_RECOVERED=1
            sleep 1
            continue
        fi

        if [ "$ELAPSED" -ge 300 ]; then
            log "WATCHDOG TIMEOUT (300s): Enabling auto-connect, setting offline mode, and resetting modem ($DEV)..."
            qmicli -p -d "$DEV" --wds-set-autoconnect-settings=enabled,roaming-allowed >/dev/null 2>&1
            qmicli -p -d "$DEV" --dms-set-operating-mode=offline >/dev/null 2>&1
            sleep 2
            qmicli -p -d "$DEV" --dms-set-operating-mode=reset >/dev/null 2>&1
            log "Modem reset triggered. Waiting 10s for USB re-enumeration..."
            reset_state
            sleep 10
            continue
        fi

        qmicli -p -d "$DEV" --wds-start-network="3gpp-profile=1" >/dev/null 2>&1
        sleep 0.2
        continue
    fi

    if [ "$DISCONNECT_START" -ne 0 ]; then
        log "Packet service connected on $DEV after $(( $(date +%s) - DISCONNECT_START ))s."
        DISCONNECT_START=0
        SOFT_RECOVERED=0
    fi

    if [ -z "$CID6" ]; then
        CID6=$(qmicli -p -d "$DEV" --wds-noop --client-no-release-cid 2>/dev/null | awk -F"'" '/CID:/ {print $2}')
        [ -n "$CID6" ] && qmicli -p -d "$DEV" --wds-set-ip-family=6 --client-cid="$CID6" --client-no-release-cid >/dev/null 2>&1
    fi

    # 1st PRIORITY: Route new IPv6 immediately without waiting on ping
    if [ -n "$CID6" ]; then
        RAW6=$(qmicli -p -d "$DEV" --wds-get-current-settings --client-cid="$CID6" --client-no-release-cid 2>&1)
        if echo "$RAW6" | grep -q "InvalidClientId"; then
            CID6=""
        elif echo "$RAW6" | grep -qE "OutOfCall|error|NoEffect"; then
            qmicli -p -d "$DEV" --wds-start-network="3gpp-profile=1,ip-type=6" --client-cid="$CID6" --client-no-release-cid >/dev/null 2>&1
            RAW6=$(qmicli -p -d "$DEV" --wds-get-current-settings --client-cid="$CID6" --client-no-release-cid 2>&1)
        fi
        if [ -n "$CID6" ] && ! echo "$RAW6" | grep -qE "OutOfCall|error|NoEffect|InvalidClientId"; then
            NEW_PREFIX=$(echo "$RAW6" | awk '/IPv6 address:/ {print $3}' | cut -d':' -f1-4)
            if [ -n "$NEW_PREFIX" ]; then
                if [ "$NEW_PREFIX" != "$CURRENT_IPV6_PREFIX" ] || ! ip -6 addr show dev "$IFACE" | grep -q "${NEW_PREFIX}::1/64"; then
                    route_ipv6_immediate "$NEW_PREFIX"
                fi
            fi
        fi
    fi

    if [ -z "$CID4" ]; then
        CID4=$(qmicli -p -d "$DEV" --wds-noop --client-no-release-cid 2>/dev/null | awk -F"'" '/CID:/ {print $2}')
        [ -n "$CID4" ] && qmicli -p -d "$DEV" --wds-set-ip-family=4 --client-cid="$CID4" --client-no-release-cid >/dev/null 2>&1
    fi

    # 2nd: Route new IPv4 immediately without waiting on ping
    if [ -n "$CID4" ]; then
        RAW4=$(qmicli -p -d "$DEV" --wds-get-current-settings --client-cid="$CID4" --client-no-release-cid 2>&1)
        if echo "$RAW4" | grep -q "InvalidClientId"; then
            CID4=""
        elif echo "$RAW4" | grep -qE "OutOfCall|error|NoEffect"; then
            qmicli -p -d "$DEV" --wds-start-network="3gpp-profile=1,ip-type=4" --client-cid="$CID4" --client-no-release-cid >/dev/null 2>&1
            RAW4=$(qmicli -p -d "$DEV" --wds-get-current-settings --client-cid="$CID4" --client-no-release-cid 2>&1)
        fi
        if [ -n "$CID4" ] && ! echo "$RAW4" | grep -qE "OutOfCall|error|NoEffect|InvalidClientId"; then
            NEW_IPV4=$(echo "$RAW4" | awk '/IPv4 address:/ {print $3}')
            NEW_MASK=$(echo "$RAW4" | awk '/IPv4 subnet mask:/ {print $4}')
            NEW_GW4=$(echo "$RAW4" | awk '/IPv4 gateway address:/ {print $4}')
            if [ -n "$NEW_IPV4" ]; then
                if [ "$NEW_IPV4" != "$CURRENT_IPV4" ] || ! ip -4 addr show dev "$IFACE" | grep -q "$NEW_IPV4/"; then
                    route_ipv4_immediate "$NEW_IPV4" "$NEW_MASK" "$NEW_GW4"
                fi
            fi
        fi
    fi

    # ==================== SPLIT IPv4 & IPv6 HEALTH CHECK (3 CONSECUTIVE PINGS) ====================
    V4_OK=1
    V6_OK=1

    # Only ping IPv6 when IPv6 did NOT just change on this pass
    if [ -n "$CURRENT_IPV6_PREFIX" ] && [ "$IP6_CHANGED_THIS_PASS" -eq 0 ]; then
        V6_SELF="${CURRENT_IPV6_ADDR:-${CURRENT_IPV6_PREFIX}::1}"
        if ping -6 -c 1 -W 1 -I "$IFACE" "$V6_SELF" >/dev/null 2>&1; then
            [ "$FAIL6" -gt 0 ] && log "IPv6 local reachable on $IFACE after $FAIL6 failed checks."
            FAIL6=0
            V6_OK=1
        else
            FAIL6=$((FAIL6 + 1))
            V6_OK=0
        fi
    fi

    # Only ping IPv4 when IPv4 did NOT just change on this pass
    if [ -n "$CURRENT_IPV4" ] && [ "$IP4_CHANGED_THIS_PASS" -eq 0 ]; then
        if ping -4 -c 1 -W 1 -I "$IFACE" "$CURRENT_IPV4" >/dev/null 2>&1 || { [ -n "${CURRENT_GW4:-}" ] && ping -4 -c 1 -W 1 -I "$IFACE" "$CURRENT_GW4" >/dev/null 2>&1; }; then
            [ "$FAIL4" -gt 0 ] && log "IPv4 local/GW reachable on $IFACE after $FAIL4 failed checks."
            FAIL4=0
            V4_OK=1
        else
            FAIL4=$((FAIL4 + 1))
            V4_OK=0
        fi
    fi

    # Case 1: BOTH IPv4 and IPv6 failed 3 consecutive pings -> full radio offline -> online cycle
    if [ -n "$CURRENT_IPV4" ] && [ -n "$CURRENT_IPV6_PREFIX" ] && [ "$FAIL4" -ge 3 ] && [ "$FAIL6" -ge 3 ]; then
        log "BOTH IPv4 & IPv6 pings failed ($FAIL4/$FAIL6 consecutive checks). Cycling radio offline -> online on $DEV..."
        qmicli -p -d "$DEV" --dms-set-operating-mode=offline >/dev/null 2>&1
        sleep 2
        qmicli -p -d "$DEV" --dms-set-operating-mode=online >/dev/null 2>&1
        qmicli -p -d "$DEV" --wds-set-autoconnect-settings=enabled,roaming-allowed >/dev/null 2>&1
        CID4=""
        CID6=""
        CURRENT_IPV4=""
        CURRENT_IPV6_PREFIX=""
        FAIL4=0
        FAIL6=0
        sleep 1
        continue
    fi

    # Case 2: ONLY IPv6 failed 3 consecutive pings -> recover IPv6 bearer first (keep IPv4 alive)
    if [ -n "$CURRENT_IPV6_PREFIX" ] && [ "$FAIL6" -ge 3 ] && [ "$V4_OK" -eq 1 ]; then
        log "IPv6 ping failed ($FAIL6 consecutive checks) while IPv4 is healthy. Restarting IPv6 bearer only on $DEV..."
        [ -n "$CID6" ] && qmicli -p -d "$DEV" --wds-noop --client-cid="$CID6" >/dev/null 2>&1
        CID6=""
        CURRENT_IPV6_PREFIX=""
        FAIL6=0
    fi

    # Case 3: ONLY IPv4 failed 3 consecutive pings -> recover IPv4 bearer only (keep IPv6 alive)
    if [ -n "$CURRENT_IPV4" ] && [ "$FAIL4" -ge 3 ] && [ "$V6_OK" -eq 1 ]; then
        log "IPv4 ping failed ($FAIL4 consecutive checks) while IPv6 is healthy. Restarting IPv4 bearer only on $DEV..."
        [ -n "$CID4" ] && qmicli -p -d "$DEV" --wds-noop --client-cid="$CID4" >/dev/null 2>&1
        CID4=""
        CURRENT_IPV4=""
        FAIL4=0
    fi

    sleep 0.05
done
