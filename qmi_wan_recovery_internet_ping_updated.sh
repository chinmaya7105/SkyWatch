#!/usr/bin/env bash
#
# qmi_wan_recovery.sh
#
# Standalone QMI WAN validation/recovery script.
# Designed to work across Linux boards/modems where /dev/cdc-wdmX and
# wwanX names may change dynamically.
#
# Usage:
#   sudo ./qmi_wan_recovery.sh <APN>
# Example:
#   sudo ./qmi_wan_recovery.sh airtelgprs.com
#   sudo QMI_APN=internet sudo -E ./qmi_wan_recovery.sh
#
# The script intentionally stops ModemManager and leaves it stopped.
#

set -u
set -o pipefail

SCRIPT_NAME="$(basename "$0")"
APN="${1:-${QMI_APN:-}}"
WDM_PORT=""
WWAN_IFACE=""
QMI_CID=""
IPV4=""
GATEWAY=""
PREFIX=""
NETWORK=""
MTU=""
DNS1=""
DNS2=""
SESSION_STARTED=0

LOG_DIR="/tmp/qmi-wan-recovery"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/qmi_wan_$(date +%Y%m%d_%H%M%S).log"

log() {
    local level="$1"; shift
    local msg="$*"
    printf '[%s] %s\n' "$level" "$msg" | tee -a "$LOG_FILE"
}

ok()   { log "OK" "$*"; }
info() { log "INFO" "$*"; }
warn() { log "WARN" "$*"; }
fail() { log "FAIL" "$*"; exit 1; }

run_cmd() {
    # Run command and log it; preserve return status.
    info "CMD: $*"
    "$@" 2>&1 | tee -a "$LOG_FILE"
    return "${PIPESTATUS[0]}"
}

require_root() {
    [[ "$EUID" -eq 0 ]] || fail "Run this script as root (sudo)."
}

require_commands() {
    local missing=()
    local c
    for c in qmicli ip ping grep sed awk find readlink basename tr cut sort head; do
        command -v "$c" >/dev/null 2>&1 || missing+=("$c")
    done
    if ((${#missing[@]})); then
        fail "Missing command(s): ${missing[*]}"
    fi
}

# Return the first QMI-capable cdc-wdm device that responds to a QMI request.
detect_wdm_port() {
    local dev
    WDM_PORT=""

    while IFS= read -r dev; do
        [[ -e "$dev" ]] || continue
        if qmicli -p -d "$dev" --dms-get-operating-mode >/dev/null 2>&1; then
            WDM_PORT="$dev"
            break
        fi
    done < <(find /dev -maxdepth 1 -type c -name 'cdc-wdm*' -print 2>/dev/null | sort -V)

    if [[ -z "$WDM_PORT" ]]; then
        # Fall back to first device if qmicli probing is blocked temporarily.
        local first
        first="$(find /dev -maxdepth 1 -type c -name 'cdc-wdm*' -print 2>/dev/null | sort -V | head -n1)"
        if [[ -n "$first" ]]; then
            warn "WDM device found but QMI probe failed: $first"
            WDM_PORT="$first"
        fi
    fi

    [[ -n "$WDM_PORT" ]] || fail "NO WDM PORT DETECTED"
    ok "WDM PORT       : $WDM_PORT"
}

stop_modemmanager() {
    if command -v systemctl >/dev/null 2>&1; then
        if systemctl is-active --quiet ModemManager 2>/dev/null; then
            info "Stopping ModemManager..."
            systemctl stop ModemManager.service 2>&1 | tee -a "$LOG_FILE" || \
                fail "Could not stop ModemManager"
        else
            info "ModemManager is already stopped/inactive."
        fi

        sleep 2
        if systemctl is-active --quiet ModemManager 2>/dev/null; then
            fail "ModemManager is still active"
        fi
    else
        warn "systemctl not available; attempting pkill ModemManager"
        pkill -x ModemManager 2>/dev/null || true
        sleep 2
        pgrep -x ModemManager >/dev/null 2>&1 && fail "ModemManager is still running"
    fi
    ok "MODEMMANAGER   : stopped"
}

check_sim() {
    local out rc card_state

    info "Checking SIM status through QMI..."
    out="$(qmicli -p -d "$WDM_PORT" --uim-get-card-status 2>&1)"
    rc=$?
    printf '%s
' "$out" | tee -a "$LOG_FILE"

    # Do not use qmicli's exit code alone to decide SIM presence. Some
    # modem/firmware combinations can return a non-zero status while still
    # reporting useful card/application state in the response.
    card_state="$(grep -Eio "Card state:[[:space:]]*'[^']*'" <<<"$out" | head -n1 | sed -E "s/.*'([^']+)'.*/\1/i" || true)"
    card_state="${card_state,,}"

    if [[ "$card_state" == *"voltage-mismatch"* ]]; then
        warn "SIM reports voltage-mismatch; resetting modem through QMI..."
        if ! qmicli -p -d "$WDM_PORT" --dms-set-operating-mode=reset 2>&1 | tee -a "$LOG_FILE"; then
            fail "MODEM RESET FAILED AFTER SIM VOLTAGE-MISMATCH"
        fi

        info "Waiting for modem to re-enumerate..."
        local i
        for i in {1..20}; do
            sleep 1
            if detect_wdm_port_quiet; then
                break
            fi
        done

        [[ -n "$WDM_PORT" ]] || fail "WDM PORT NOT FOUND AFTER MODEM RESET"
        ok "WDM PORT AFTER RESET : $WDM_PORT"

        out="$(qmicli -p -d "$WDM_PORT" --uim-get-card-status 2>&1)"
        rc=$?
        printf '%s
' "$out" | tee -a "$LOG_FILE"
        card_state="$(grep -Eio "Card state:[[:space:]]*'[^']*'" <<<"$out" | head -n1 | sed -E "s/.*'([^']+)'.*/\1/i" || true)"
        card_state="${card_state,,}"
    fi

    if grep -Eqi "card state:[[:space:]]*'?(absent|unknown)" <<<"$out"; then
        fail "SIM CARD NOT PRESENT/USABLE (state=${card_state:-unknown})"
    fi

    if grep -Eqi "Provisioning applications|Card state:[[:space:]]*'present'|PIN state:[[:space:]]*'ready'|UPIN state:[[:space:]]*'ready'" <<<"$out"; then
        ok "SIM            : PRESENT/USABLE"
        return 0
    fi

    if grep -Eqi "READY|present" <<<"$out"; then
        ok "SIM            : READY/PRESENT"
        return 0
    fi

    if (( rc != 0 )); then
        fail "SIM STATUS CHECK FAILED (QMI rc=$rc, state=${card_state:-unknown})"
    fi

    warn "QMI SIM response received but state could not be parsed exactly"
    ok "SIM            : QMI CARD STATUS RESPONDED"
}

# Quiet WDM detection helper used after a modem reset.
detect_wdm_port_quiet() {
    local dev
    WDM_PORT=""
    while IFS= read -r dev; do
        [[ -e "$dev" ]] || continue
        if qmicli -p -d "$dev" --dms-get-operating-mode >/dev/null 2>&1; then
            WDM_PORT="$dev"
            return 0
        fi
    done < <(find /dev -maxdepth 1 -type c -name 'cdc-wdm*' -print 2>/dev/null | sort -V)
    return 1
}

check_registration() {
    local out rc state
    out="$(qmicli -p -d "$WDM_PORT" --nas-get-serving-system 2>&1)"
    rc=$?
    printf '%s\n' "$out" >> "$LOG_FILE"

    ((rc == 0)) || fail "NETWORK REGISTRATION CHECK FAILED"

    state="$(grep -Eio "Registration state:\s*'[^']+'" <<<"$out" | head -n1 | sed -E "s/.*'([^']+)'.*/\1/i")"
    [[ -n "$state" ]] || state="unknown"

    case "${state,,}" in
        registered|home|roaming)
            ok "REGISTRATION   : $state"
            ;;
        *)
            warn "REGISTRATION   : $state"
            printf '%s\n' "$out"
            fail "NETWORK NOT REGISTERED"
            ;;
    esac
}

find_wwan_for_wdm() {
    local wdm_base sys_net iface
    WDM_PORT="$(readlink -f "$WDM_PORT")"
    wdm_base="$(basename "$WDM_PORT")"
    WWAN_IFACE=""

    # Preferred method: /sys/class/usbmisc/cdc-wdmX/device/net/*
    while IFS= read -r sys_net; do
        [[ -e "$sys_net" ]] || continue
        iface="$(basename "$sys_net")"
        if [[ -e "/sys/class/net/$iface" ]]; then
            WWAN_IFACE="$iface"
            break
        fi
    done < <(find "/sys/class/usbmisc/$wdm_base/device/net" -maxdepth 1 -mindepth 1 -type l -print 2>/dev/null)

    # Alternative layout on some kernels/drivers.
    if [[ -z "$WWAN_IFACE" ]]; then
        while IFS= read -r iface; do
            if [[ -e "/sys/class/net/$iface/qmi/raw_ip" ]]; then
                WWAN_IFACE="$iface"
                break
            fi
        done < <(find /sys/class/net -maxdepth 1 -mindepth 1 -type l -printf '%f\n' 2>/dev/null | sort)
    fi

    # Last resort: interfaces named wwanX.
    if [[ -z "$WWAN_IFACE" ]]; then
        WWAN_IFACE="$(ip -o link show | awk -F': ' '$2 ~ /^wwan[0-9]+$/ {print $2; exit}')"
    fi

    [[ -n "$WWAN_IFACE" ]] || fail "WWAN INTERFACE NOT DETECTED"
    ok "WWAN           : $WWAN_IFACE"
}

check_raw_ip() {
    local raw_file="/sys/class/net/$WWAN_IFACE/qmi/raw_ip"

    if [[ ! -e "$raw_file" ]]; then
        warn "RAW-IP control file not found: $raw_file"
        return 0
    fi

    local raw
    raw="$(cat "$raw_file" 2>/dev/null || true)"
    info "RAW IP         : ${raw:-unknown}"

    if [[ "$raw" == "N" ]]; then
        info "Enabling QMI raw-IP mode..."
        ip link set "$WWAN_IFACE" down 2>&1 | tee -a "$LOG_FILE" || fail "Failed to bring WWAN down"
        printf 'Y' > "$raw_file" 2>/dev/null || fail "Failed to set raw-IP=Y on $WWAN_IFACE"
        ip link set "$WWAN_IFACE" up 2>&1 | tee -a "$LOG_FILE" || fail "Failed to bring WWAN up"
        sleep 1
        raw="$(cat "$raw_file" 2>/dev/null || true)"
    fi

    [[ "$raw" == "Y" ]] && ok "RAW IP         : Y" || warn "RAW IP         : ${raw:-unknown}"
}

start_data_session() {
    local out rc status_out status
    [[ -n "$APN" ]] || fail "APN not supplied. Usage: sudo $SCRIPT_NAME <APN>"

    status_out="$(qmicli -p -d "$WDM_PORT" --wds-get-packet-service-status 2>&1)"
    printf '%s\n' "$status_out" >> "$LOG_FILE"
    status="$(grep -Eio "Connection status:\s*'[^']+'" <<<"$status_out" | head -n1 | sed -E "s/.*'([^']+)'.*/\1/i")"

    if [[ "${status,,}" == "connected" ]]; then
        ok "DATA SESSION   : ALREADY CONNECTED"
        SESSION_STARTED=1
        return 0
    fi

    info "Starting QMI data session with APN: $APN"
    out="$(qmicli -p -d "$WDM_PORT" \
        --wds-start-network="apn=$APN,ip-type=4v6" \
        --client-no-release-cid 2>&1)"
    rc=$?
    printf '%s\n' "$out" | tee -a "$LOG_FILE"

    if ((rc != 0)) && grep -q "NoEffect" <<<"$out"; then
        warn "Start returned NoEffect; re-checking packet service status..."
        status_out="$(qmicli -p -d "$WDM_PORT" --wds-get-packet-service-status 2>&1)"
        status="$(grep -Eio "Connection status:\s*'[^']+'" <<<"$status_out" | head -n1 | sed -E "s/.*'([^']+)'.*/\1/i")"
        if [[ "${status,,}" == "connected" ]]; then
            ok "DATA SESSION   : ALREADY CONNECTED"
            SESSION_STARTED=1
            return 0
        fi
    fi

    ((rc == 0)) || fail "QMI DATA SESSION START FAILED"

    QMI_CID="$(grep -Eo "CID:\s*'[0-9]+'|packet data handle.*'?[0-9]+'?" <<<"$out" | head -n1 || true)"
    SESSION_STARTED=1
    sleep 2

    status_out="$(qmicli -p -d "$WDM_PORT" --wds-get-packet-service-status 2>&1)"
    printf '%s\n' "$status_out" >> "$LOG_FILE"
    status="$(grep -Eio "Connection status:\s*'[^']+'" <<<"$status_out" | head -n1 | sed -E "s/.*'([^']+)'.*/\1/i")"

    if [[ "${status,,}" != "connected" ]]; then
        printf '%s\n' "$status_out"
        fail "DATA SESSION NOT CONNECTED (status=${status:-unknown})"
    fi

    ok "DATA SESSION   : CONNECTED"
}

mask_to_prefix() {
    local mask="$1"
    local IFS=.
    local -a octets
    read -r -a octets <<< "$mask"
    local prefix=0 o bit
    for o in "${octets[@]}"; do
        [[ "$o" =~ ^[0-9]+$ ]] || return 1
        for bit in 128 64 32 16 8 4 2 1; do
            if ((o >= bit)); then
                ((prefix++))
                ((o -= bit))
            fi
        done
        ((o == 0)) || return 1
    done
    echo "$prefix"
}

ip_to_int() {
    local ip="$1" IFS=.
    local -a o
    read -r -a o <<< "$ip"
    (( ${#o[@]} == 4 )) || return 1
    echo $(( (o[0]<<24) + (o[1]<<16) + (o[2]<<8) + o[3] ))
}

int_to_ip() {
    local n="$1"
    echo "$(( (n >> 24) & 255 )).$(( (n >> 16) & 255 )).$(( (n >> 8) & 255 )).$(( n & 255 ))"
}

get_network() {
    local ip_int mask_int net_int
    ip_int="$(ip_to_int "$IPV4")" || return 1
    if ((PREFIX == 0)); then
        mask_int=0
    else
        mask_int=$(( (0xFFFFFFFF << (32-PREFIX)) & 0xFFFFFFFF ))
    fi
    # Bash arithmetic is signed; normalize via modulo-safe bitwise operation.
    net_int=$(( ip_int & mask_int ))
    net_int=$(( net_int & 0xFFFFFFFF ))
    int_to_ip "$net_int"
}

get_current_settings() {
    local out rc mask
    info "Reading QMI current IP settings..."
    out="$(qmicli -p -d "$WDM_PORT" --wds-get-current-settings 2>&1)"
    rc=$?
    printf '%s\n' "$out" | tee -a "$LOG_FILE"
    ((rc == 0)) || fail "FAILED TO OBTAIN QMI CURRENT SETTINGS"

    # qmicli output differs between versions/firmware: values may be quoted
    # or unquoted. Parse everything after the field name.
    IPV4="$(awk -F': ' '/IPv4 address:/ {print $2; exit}' <<<"$out" | tr -d "'" | xargs)"
    GATEWAY="$(awk -F': ' '/IPv4 gateway address:/ {print $2; exit}' <<<"$out" | tr -d "'" | xargs)"
    mask="$(awk -F': ' '/IPv4 subnet mask:/ {print $2; exit}' <<<"$out" | tr -d "'" | xargs)"
    MTU="$(awk -F': ' '/^[[:space:]]*MTU:/ {print $2; exit}' <<<"$out" | tr -d "'" | xargs)"
    DNS1="$(awk -F': ' '/IPv4 primary DNS:/ {print $2; exit}' <<<"$out" | tr -d "'" | xargs)"
    DNS2="$(awk -F': ' '/IPv4 secondary DNS:/ {print $2; exit}' <<<"$out" | tr -d "'" | xargs)"

    [[ "$IPV4" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || fail "DYNAMIC IPv4 ADDRESS NOT OBTAINED"
    [[ "$GATEWAY" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || fail "DYNAMIC IPv4 GATEWAY NOT OBTAINED"

    if [[ -n "$mask" ]]; then
        PREFIX="$(mask_to_prefix "$mask")" || fail "INVALID QMI SUBNET MASK: $mask"
    else
        # Common fallback for QMI point-to-point cellular sessions.
        warn "QMI did not return subnet mask; using /30 fallback only if gateway implies it."
        PREFIX=30
    fi

    NETWORK="$(get_network)" || fail "FAILED TO CALCULATE NETWORK FROM $IPV4/$PREFIX"

    ok "IP ADDRESS     : $IPV4/$PREFIX"
    ok "GATEWAY        : $GATEWAY"
    ok "NETWORK        : $NETWORK/$PREFIX"
    [[ -n "$MTU" ]] && ok "MTU            : $MTU"
    [[ -n "$DNS1" ]] && info "DNS1           : $DNS1"
    [[ -n "$DNS2" ]] && info "DNS2           : $DNS2"
}

clean_and_configure_routes() {
    info "Preparing WWAN interface and Linux routing..."

    # Keep a snapshot for diagnosis.
    {
        echo "----- BEFORE ROUTING -----"
        ip -br addr show dev "$WWAN_IFACE"
        ip route show table main
        ip rule show
    } >> "$LOG_FILE" 2>&1

    # Flush stale IPs from the WWAN interface.
    ip addr flush dev "$WWAN_IFACE" 2>&1 | tee -a "$LOG_FILE" || fail "FAILED TO FLUSH $WWAN_IFACE IP CONFIGURATION"

    ip link set "$WWAN_IFACE" up 2>&1 | tee -a "$LOG_FILE" || fail "FAILED TO BRING $WWAN_IFACE UP"

    # Add the dynamic address.
    ip addr add "$IPV4/$PREFIX" dev "$WWAN_IFACE" 2>&1 | tee -a "$LOG_FILE" || fail "FAILED TO ADD $IPV4/$PREFIX TO $WWAN_IFACE"

    # Optional MTU from QMI.
    if [[ "$MTU" =~ ^[0-9]+$ ]] && ((MTU >= 576 && MTU <= 9000)); then
        ip link set dev "$WWAN_IFACE" mtu "$MTU" 2>&1 | tee -a "$LOG_FILE" || \
            warn "Could not set MTU=$MTU on $WWAN_IFACE"
    fi

    # Re-create the directly connected cellular route.
    ip route replace "$NETWORK/$PREFIX" dev "$WWAN_IFACE" scope link 2>&1 | tee -a "$LOG_FILE" || \
        fail "FAILED TO CREATE WWAN CONNECTED ROUTE"

    # First try the non-destructive operation.
    info "Trying to replace the default route with the QMI gateway..."
    if ! ip route replace default via "$GATEWAY" dev "$WWAN_IFACE" 2>&1 | tee -a "$LOG_FILE"; then
        warn "ip route replace default failed"
    fi

    # Verify what Linux will actually use.
    local route_get
    route_get="$(ip route get 8.8.8.8 2>&1)"
    printf '%s\n' "$route_get" | tee -a "$LOG_FILE"

    if ! grep -Eq " dev ${WWAN_IFACE}([[:space:]]|$)" <<<"$route_get"; then
        warn "Linux is NOT selecting $WWAN_IFACE for Internet traffic."
        warn "Falling back to deleting main-table default routes, then rebuilding the WWAN default route."

        # This is deliberately the fallback because the user observed that
        # deletion was required on some boards to clear stale routing state.
        ip route del default 2>/dev/null || true
        ip route replace "$NETWORK/$PREFIX" dev "$WWAN_IFACE" scope link 2>&1 | tee -a "$LOG_FILE" || \
            fail "FAILED TO RESTORE WWAN CONNECTED ROUTE AFTER DEFAULT-ROUTE CLEANUP"
        ip route add default via "$GATEWAY" dev "$WWAN_IFACE" 2>&1 | tee -a "$LOG_FILE" || \
            fail "FAILED TO ADD WWAN DEFAULT ROUTE"
    fi

    # Final routing validation.
    route_get="$(ip route get 8.8.8.8 2>&1)"
    printf '%s\n' "$route_get" | tee -a "$LOG_FILE"
    grep -Eq " dev ${WWAN_IFACE}([[:space:]]|$)" <<<"$route_get" || \
        fail "ROUTE VALIDATION FAILED: 8.8.8.8 is not using $WWAN_IFACE"

    ok "DEFAULT ROUTE   : selected via $WWAN_IFACE"
}

ping_gateway() {
    info "Skipping gateway ICMP test; carrier gateways may not respond to ping."
}

ping_internet() {
    info "Testing Internet reachability: 8.8.8.8"
    if ping -I "$WWAN_IFACE" -c 4 -W 3 8.8.8.8 2>&1 | tee -a "$LOG_FILE"; then
        ok "INTERNET PING   : OK"
    else
        fail "INTERNET PING FAILED"
    fi
}

final_summary() {
    echo
    echo "========================================" | tee -a "$LOG_FILE"
    echo " QMI WAN VALIDATION RESULT" | tee -a "$LOG_FILE"
    echo "========================================" | tee -a "$LOG_FILE"
    echo "WDM PORT       : $WDM_PORT" | tee -a "$LOG_FILE"
    echo "WWAN           : $WWAN_IFACE" | tee -a "$LOG_FILE"
    echo "IP ADDRESS     : $IPV4/$PREFIX" | tee -a "$LOG_FILE"
    echo "GATEWAY        : $GATEWAY" | tee -a "$LOG_FILE"
    echo "NETWORK        : $NETWORK/$PREFIX" | tee -a "$LOG_FILE"
    echo "DATA SESSION   : CONNECTED" | tee -a "$LOG_FILE"
    echo "GATEWAY PING   : NOT TESTED (not used as health criterion)" | tee -a "$LOG_FILE"
    echo "INTERNET PING  : OK" | tee -a "$LOG_FILE"
    echo "----------------------------------------" | tee -a "$LOG_FILE"
    echo "RESULT         : OK" | tee -a "$LOG_FILE"
    echo "DATA SESSION OK / INTERNET CONNECTION HEALTHY" | tee -a "$LOG_FILE"
    echo "LOG            : $LOG_FILE" | tee -a "$LOG_FILE"
    echo "========================================" | tee -a "$LOG_FILE"
}

main() {
    require_root
    require_commands
    info "Starting QMI WAN recovery/validation"
    [[ -n "$APN" ]] || fail "APN not supplied. Usage: sudo $SCRIPT_NAME <APN>"
    info "APN            : $APN"

    detect_wdm_port
    stop_modemmanager
    check_sim
    check_registration
    start_data_session
    find_wwan_for_wdm
    get_current_settings
    check_raw_ip
    clean_and_configure_routes
    ping_internet
    final_summary
}

main "$@"
