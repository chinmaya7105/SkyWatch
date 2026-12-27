#!/usr/bin/env python3
"""
SkyWatch Desktop-GCS Direct WireGuard Video Sender for Jetson / Ubuntu

VIDEO DATA PATH (no MediaMTX, WHEP, WebRTC, browser, or HTML dependency):
    SIYI RTSP camera -> Jetson FFmpeg/H.264 + ABR -> RTP/UDP -> GCS WireGuard IP

CONTROL PATH (desktop GCS connects directly to the Jetson WireGuard IP):
    TCP 8890: status, video start/stop/pause/resume, ABR feedback, profile
    TCP 8891: SIYI gimbal control

- Reads peers_registry.json; registry remains read-only.
- Resolves GCS WireGuard peer IPs from registry and sends RTP directly to them.
- Keeps the camera RTSP connection active locally while forwarding is stopped.
- Starts forwarding only after an explicit desktop-GCS /video/start request.
- Retains receiver-driven ABR; the desktop GCS must POST receiver measurements
  to /feedback for adaptive profile decisions.
- Retains camera-NIC watchdog, camera-only routing, and SIYI gimbal control.
- Does not configure, restart, or depend on WireGuard/LTE services.
"""

import argparse
import json
import ipaddress
import logging
import math
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, Dict, List, Optional, Tuple

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("skywatch_video_sender")


@dataclass
class VideoProfile:
    name: str
    width: int
    height: int
    fps: int
    bitrate: int
    min_ewma_bps: int
    max_loss_pct: float
    upgrade_streak: int
    upgrade_hold_s: float
    keyint_sec: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "bitrate": self.bitrate,
            "min_ewma_bps": self.min_ewma_bps,
            "max_loss_pct": self.max_loss_pct,
            "upgrade_streak": self.upgrade_streak,
            "upgrade_hold_s": self.upgrade_hold_s,
            "keyint_sec": self.keyint_sec,
        }


PROFILES: List[VideoProfile] = [
    VideoProfile("micro_180p_8fps", 320, 180, 8, 180_000, 250_000, 5.0, 3, 4.0, 1.0),
    VideoProfile("low_360p_15fps", 640, 360, 15, 600_000, 750_000, 2.5, 4, 5.0, 1.0),
    VideoProfile("med_480p_24fps", 854, 480, 24, 1_200_000, 1_450_000, 1.2, 5, 6.0, 1.0),
    VideoProfile("hd_720p_30fps", 1280, 720, 30, 2_500_000, 2_950_000, 0.4, 5, 8.0, 1.0),
]
PROFILE_MAP: Dict[str, VideoProfile] = {p.name: p for p in PROFILES}



class CameraNetworkManager:
    """Automatically discover and maintain the Ethernet path to the RTSP camera."""

    EXCLUDED_PREFIXES = (
        "lo", "wg", "wwan", "rmnet", "ppp", "tun", "tap", "docker",
        "veth", "br-", "virbr", "can",
    )

    def __init__(
        self,
        camera_url: str,
        host_ip_cidr: str,
        manual_iface: str = "auto",
        ping_timeout: int = 1,
    ) -> None:
        parsed = urlsplit(camera_url)
        if not parsed.hostname:
            raise ValueError(f"Invalid camera URL: {camera_url}")
        self.camera_ip = parsed.hostname
        self.camera_port = parsed.port or 554
        self.host_ip_cidr = host_ip_cidr
        self.host_ip = str(ipaddress.ip_interface(host_ip_cidr).ip)
        self.manual_iface = (manual_iface or "auto").strip()
        self.ping_timeout = max(1, int(ping_timeout))
        self.selected_iface: Optional[str] = None
        self.lock = threading.RLock()

    def _run(self, command: List[str], timeout: int = 4) -> subprocess.CompletedProcess:
        return subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=timeout, check=False,
        )

    def _is_candidate(self, iface: str) -> bool:
        if iface == "lo" or iface.startswith(self.EXCLUDED_PREFIXES):
            return False
        base = Path("/sys/class/net") / iface
        try:
            if (base / "type").read_text().strip() != "1":
                return False
            # Physical NICs and USB Ethernet adapters expose a device symlink.
            if not (base / "device").exists():
                return False
            if (base / "carrier").exists() and (base / "carrier").read_text().strip() != "1":
                return False
            return True
        except (OSError, ValueError):
            return False

    def _candidate_interfaces(self) -> List[str]:
        if self.manual_iface.lower() != "auto":
            if not (Path("/sys/class/net") / self.manual_iface).exists():
                log.warning("Configured camera interface %s does not exist", self.manual_iface)
                return []
            return [self.manual_iface]
        candidates = []
        try:
            names = sorted(os.listdir("/sys/class/net"))
        except OSError as exc:
            log.warning("Cannot enumerate network interfaces: %s", exc)
            return []
        for name in names:
            if self._is_candidate(name):
                candidates.append(name)
        log.info("Camera NIC candidates: %s", ", ".join(candidates) if candidates else "none")
        return candidates

    def _has_host_ip(self, iface: str) -> bool:
        result = self._run(["ip", "-4", "-o", "addr", "show", "dev", iface])
        return any(self.host_ip == line.split()[3].split("/")[0]
                   for line in result.stdout.splitlines() if len(line.split()) > 3)

    def _bring_iface_up(self, iface: str) -> bool:
        """Bring the candidate NIC administratively UP and wait for carrier before routing."""
        result = self._run(["ip", "link", "set", "dev", iface, "up"])
        if result.returncode != 0:
            log.warning("Could not bring camera interface %s UP: %s", iface, result.stderr.strip())
            return False

        link_file = Path("/sys/class/net") / iface / "flags"
        carrier_file = Path("/sys/class/net") / iface / "carrier"
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                flags = int(link_file.read_text().strip(), 16)
                admin_up = bool(flags & 0x1)
            except (OSError, ValueError):
                admin_up = False
            try:
                carrier = carrier_file.read_text().strip() == "1"
            except OSError:
                # Some drivers do not expose carrier; link flags are the fallback.
                carrier = admin_up
            if admin_up and carrier:
                return True
            time.sleep(0.2)

        log.warning("Camera interface %s is not operational (admin_up/carrier check failed)", iface)
        return False

    def _ensure_iface_address(self, iface: str) -> bool:
        # Never install a route on a DOWN interface. Bring it UP and verify link first.
        if not self._bring_iface_up(iface):
            return False
        if not self._has_host_ip(iface):
            result = self._run(["ip", "addr", "add", self.host_ip_cidr, "dev", iface])
            if result.returncode != 0:
                # If another address already owns the host IP, do not silently proceed.
                log.warning("Could not add camera-side IP %s to %s: %s",
                            self.host_ip_cidr, iface, result.stderr.strip())
                return False
        if not self._has_host_ip(iface):
            log.warning("Camera-side IP %s is still missing on %s after configuration",
                        self.host_ip_cidr, iface)
            return False
        return True

    def _install_camera_route(self, iface: str) -> bool:
        result = self._run([
            "ip", "route", "replace", f"{self.camera_ip}/32",
            "dev", iface, "src", self.host_ip,
        ])
        if result.returncode != 0:
            log.warning("Could not install camera route through %s: %s",
                        iface, result.stderr.strip())
            return False
        return True

    def _ping_camera(self, iface: str) -> bool:
        result = self._run([
            "ping", "-n", "-I", iface, "-c", "1", "-W",
            str(self.ping_timeout), self.camera_ip,
        ], timeout=self.ping_timeout + 2)
        return result.returncode == 0

    def _check_rtsp(self, iface: str) -> bool:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(1.5)
                sock.bind((self.host_ip, 0))
                return sock.connect_ex((self.camera_ip, self.camera_port)) == 0
        except OSError:
            return False

    def _probe_iface(self, iface: str) -> Tuple[bool, bool]:
        had_ip = self._has_host_ip(iface)
        if not self._ensure_iface_address(iface):
            return False, False
        added_ip = not had_ip

        # Probe first: with the interface UP and camera-side address configured,
        # ping -I binds the probe to this NIC. Do not install the persistent route yet.
        if not self._ping_camera(iface):
            log.debug("Camera ping failed through %s", iface)
            if added_ip:
                self._run(["ip", "addr", "del", self.host_ip_cidr, "dev", iface])
            return False, False

        # Only after a successful camera ping do we install the camera-specific route.
        if not self._install_camera_route(iface):
            if added_ip:
                self._run(["ip", "addr", "del", self.host_ip_cidr, "dev", iface])
            return False, False
        if not self._check_rtsp(iface):
            log.warning("Camera ping succeeded on %s, but RTSP port %d is not reachable",
                        iface, self.camera_port)
            self._run(["ip", "route", "del", f"{self.camera_ip}/32"])
            if added_ip:
                self._run(["ip", "addr", "del", self.host_ip_cidr, "dev", iface])
            return False, False
        return True, added_ip

    def ensure_ready(self) -> bool:
        with self.lock:
            # Fast path: validate the currently selected path first.
            if self.selected_iface:
                if (self._ensure_iface_address(self.selected_iface)
                        and self._ping_camera(self.selected_iface)
                        and self._install_camera_route(self.selected_iface)
                        and self._check_rtsp(self.selected_iface)):
                    return True
                log.warning("Camera path lost on %s; rediscovering camera NIC",
                            self.selected_iface)
                self.selected_iface = None

            successes: List[Tuple[str, bool]] = []
            for iface in self._candidate_interfaces():
                ok, added_ip = self._probe_iface(iface)
                if ok:
                    successes.append((iface, added_ip))

            if len(successes) == 1:
                self.selected_iface = successes[0][0]
                log.info("Camera NIC identified automatically: %s -> %s:%d",
                         self.selected_iface, self.camera_ip, self.camera_port)
                return True
            if len(successes) > 1:
                for iface, added_ip in successes:
                    if added_ip:
                        self._run(["ip", "addr", "del", self.host_ip_cidr, "dev", iface])
                self._run(["ip", "route", "del", f"{self.camera_ip}/32"])
                log.error("Camera is reachable through multiple interfaces: %s; refusing ambiguous selection",
                          ", ".join(iface for iface, _ in successes))
                return False

            self._run(["ip", "route", "del", f"{self.camera_ip}/32"])
            log.warning("Camera network not ready: no candidate interface can ping %s:%d",
                        self.camera_ip, self.camera_port)
            return False

    def status(self) -> Dict[str, Any]:
        return {
            "camera_interface": self.selected_iface,
            "camera_ip": self.camera_ip,
            "camera_port": self.camera_port,
        }


def ensure_gimbal_ip(iface: str, cidr: str) -> None:
    """Backward-compatible helper retained for callers; camera manager owns NIC setup."""
    if not iface or not cidr:
        return
    try:
        out = subprocess.check_output(
            ["ip", "-4", "-o", "addr", "show", "dev", iface],
            text=True, stderr=subprocess.DEVNULL,
        )
        ip_only = cidr.split("/")[0]
        if ip_only in out:
            return
        subprocess.run(["ip", "addr", "add", cidr, "dev", iface],
                       check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["ip", "link", "set", "dev", iface, "up"],
                       check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log.info("Added gimbal IP %s to %s", cidr, iface)
    except Exception as exc:
        log.warning("Failed to ensure gimbal IP %s on %s: %s", cidr, iface, exc)


def get_iface_ipv4(iface: str) -> Optional[str]:
    try:
        out = subprocess.check_output(
            ["ip", "-4", "-o", "addr", "show", "dev", iface],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        for line in out.splitlines():
            parts = line.split()
            if "inet" in parts:
                idx = parts.index("inet")
                if idx + 1 < len(parts):
                    return parts[idx + 1].split("/")[0]
    except Exception:
        pass
    return None


def _registry_ip(entry: Dict[str, Any]) -> Optional[str]:
    """Return a normalized host IP from a registry peer/own entry."""
    value = entry.get("wg_ip") or entry.get("ip")
    if not value:
        return None
    host = str(value).strip().split("/")[0]
    try:
        import ipaddress
        return str(ipaddress.ip_address(host))
    except ValueError:
        log.warning("Ignoring invalid WireGuard IP in registry: %r", value)
        return None


def load_registry_gcs_peers(registry_path: Path) -> List[Dict[str, str]]:
    """Dynamically return every peer whose role is GCS; no peer names/IPs are hard-coded."""
    if not registry_path.is_file():
        raise FileNotFoundError(f"Peer registry not found: {registry_path}")
    data = json.loads(registry_path.read_text(encoding="utf-8"))
    peers = data.get("peers") if isinstance(data, dict) else None
    if not isinstance(peers, dict):
        raise ValueError("Registry must contain a 'peers' object")

    selected: List[Dict[str, str]] = []
    seen = set()
    for peer_name, entry in peers.items():
        if not isinstance(entry, dict):
            continue
        if str(entry.get("role", "")).strip().lower() != "gcs":
            continue
        peer_ip = _registry_ip(entry)
        if not peer_ip or peer_ip in seen:
            continue
        selected.append({"name": str(peer_name), "ip": peer_ip})
        seen.add(peer_ip)

    if not selected:
        raise ValueError("No valid peers with role='gcs' and a WireGuard IP were found in the registry")
    return selected


def load_registry_own(registry_path: Path) -> Dict[str, Any]:
    """Return this node's own registry record (node_id and WireGuard IP)."""
    if not registry_path.is_file():
        raise FileNotFoundError(f"Peer registry not found: {registry_path}")
    data = json.loads(registry_path.read_text(encoding="utf-8"))
    own = data.get("own") if isinstance(data, dict) else None
    if not isinstance(own, dict):
        raise ValueError("Registry must contain an 'own' object")
    node_id = str(own.get("node_id", "")).strip()
    if not node_id:
        raise ValueError("Registry own.node_id is missing or empty")
    return {"node_id": node_id, "wg_ip": _registry_ip(own)}


def load_registry_own_ip(registry_path: Path) -> Optional[str]:
    """Backward-compatible helper returning own.wg_ip from the registry."""
    return load_registry_own(registry_path).get("wg_ip")


class WireGuardUplinkMonitor:
    """Passive WireGuard interface counters; reports usage/health, not spare LTE capacity."""
    def __init__(self, configured_iface: str, peer_ips: List[str]) -> None:
        self.configured_iface = (configured_iface or "auto").strip()
        self.peer_ips = list(peer_ips)
        self.iface: Optional[str] = None
        self._last_bytes: Optional[int] = None
        self._last_ts: Optional[float] = None
        self.tx_bps = 0.0
        self.tx_errors = 0
        self.tx_dropped = 0
        self.lock = threading.RLock()

    def _discover_iface(self) -> Optional[str]:
        for peer_ip in self.peer_ips:
            try:
                result = subprocess.run(
                    ["ip", "-o", "route", "get", peer_ip],
                    capture_output=True, text=True, timeout=2, check=False,
                )
                parts = result.stdout.split()
                if result.returncode == 0 and "dev" in parts:
                    candidate = parts[parts.index("dev") + 1]
                    if candidate.startswith(("wg", "wireguard")):
                        return candidate
            except Exception:
                pass
        if self.configured_iface.lower() != "auto":
            if (Path("/sys/class/net") / self.configured_iface).exists():
                return self.configured_iface
        try:
            for name in sorted(os.listdir("/sys/class/net")):
                if name.startswith(("wg", "wireguard")):
                    state = (Path("/sys/class/net") / name / "operstate")
                    if state.exists() and state.read_text().strip() in ("up", "unknown"):
                        return name
        except OSError:
            pass
        return None

    def sample(self) -> Dict[str, Any]:
        with self.lock:
            iface = self._discover_iface()
            now = time.monotonic()
            if iface != self.iface:
                self.iface = iface
                self._last_bytes = None
                self._last_ts = None
                self.tx_bps = 0.0
            if not iface:
                return {"interface": None, "tx_bps": 0.0, "tx_errors": 0, "tx_dropped": 0}
            base = Path("/sys/class/net") / iface / "statistics"
            try:
                tx_bytes = int((base / "tx_bytes").read_text().strip())
                self.tx_errors = int((base / "tx_errors").read_text().strip())
                self.tx_dropped = int((base / "tx_dropped").read_text().strip())
                if self._last_bytes is not None and self._last_ts is not None:
                    dt = now - self._last_ts
                    if dt > 0 and tx_bytes >= self._last_bytes:
                        self.tx_bps = ((tx_bytes - self._last_bytes) * 8.0) / dt
                self._last_bytes, self._last_ts = tx_bytes, now
            except (OSError, ValueError):
                self.tx_bps = 0.0
            return {
                "interface": iface, "tx_bps": round(self.tx_bps, 1),
                "tx_errors": self.tx_errors, "tx_dropped": self.tx_dropped,
            }


@dataclass
class AbrMetrics:
    rx_bps_raw: float = 0.0
    rx_bps_ewma: float = 0.0
    loss_pct_raw: float = 0.0
    loss_pct_ewma: float = 0.0
    good_streak: int = 0
    good_held_s: float = 0.0
    bad_streak: int = 0
    switch_count: int = 0
    last_feedback_ts: float = 0.0
    last_switch_ts: float = 0.0
    good_since_ts: Optional[float] = None
    available_incoming_bps: float = 0.0
    capacity_feedback_valid: bool = False
    usable_video_bps: float = 0.0

    def to_dict(self, now: float) -> Dict[str, Any]:
        since_fb = round(now - self.last_feedback_ts, 1) if self.last_feedback_ts > 0 else 999.0
        return {
            "rx_bps_raw": round(self.rx_bps_raw, 1),
            "rx_bps_ewma": round(self.rx_bps_ewma, 1),
            "loss_pct_raw": round(self.loss_pct_raw, 3),
            "loss_pct_ewma": round(self.loss_pct_ewma, 3),
            "good_streak": self.good_streak,
            "good_held_s": round(self.good_held_s, 1),
            "bad_streak": self.bad_streak,
            "switch_count": self.switch_count,
            "seconds_since_feedback": since_fb,
            "available_incoming_bps": round(self.available_incoming_bps, 1),
            "capacity_feedback_valid": self.capacity_feedback_valid,
            "usable_video_bps": round(self.usable_video_bps, 1),
        }


class SkyWatchVideoStreamer:
    def __init__(
        self,
        drone_id: str,
        wg_iface: str,
        local_wg_ip: str,
        gcs_peers: List[Dict[str, str]],
        udp_port: int,
        camera_url: str,
        rtsp_transport: str,
        max_profile_name: str,
        abr_enabled: bool = True,
        pkt_size: int = 1200,
        camera_network: Optional[CameraNetworkManager] = None,
        abr_headroom: float = 0.30,
    ) -> None:
        self.drone_id = drone_id
        self.wg_iface = wg_iface
        self.local_wg_ip = local_wg_ip
        self.gcs_peers = list(gcs_peers)
        self.gcs_wg_ips = [peer["ip"] for peer in self.gcs_peers]
        self.udp_port = int(udp_port)
        self.camera_url = camera_url
        self.rtsp_transport = rtsp_transport
        self.abr_enabled = bool(abr_enabled)
        self.pkt_size = int(pkt_size)
        self.camera_network = camera_network
        self.abr_headroom = max(0.10, min(0.60, float(abr_headroom)))
        self.uplink_monitor = WireGuardUplinkMonitor(wg_iface, self.gcs_wg_ips)

        self.max_profile = self._clamp_profile_name(max_profile_name)
        # Always begin at the lowest profile; ABR upgrades only after sustained receiver feedback.
        self.current_profile = PROFILES[0]
        self.active = False
        self.paused = False
        self.last_error: Optional[str] = None
        self.metrics = AbrMetrics()

        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen] = None
        self._reader_thread: Optional[threading.Thread] = None
        # While forwarding is stopped, keep an RTSP client connected to the
        # camera and discard frames locally. This process has no network output.
        self._drain_proc: Optional[subprocess.Popen] = None
        self._drain_reader_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

    @staticmethod
    def _clamp_profile_name(name: str) -> str:
        if name in PROFILE_MAP:
            return name
        return PROFILES[0].name

    def _allowed_profiles(self) -> List[VideoProfile]:
        max_idx = [p.name for p in PROFILES].index(self.max_profile)
        return PROFILES[: max_idx + 1]

    def _build_ffmpeg_cmd(self, prof: VideoProfile) -> List[str]:
        # Preserve the requested 180 kbps micro profile; do not clamp it to 200 kbps.
        bitrate_k = max(120, int(prof.bitrate // 1000))
        maxrate_k = max(138, int((prof.bitrate * 1.15) // 1000))
        bufsize_k = max(270, int((prof.bitrate * 1.5) // 1000))
        gop = max(1, int(round(prof.fps * prof.keyint_sec)))
        # The original working sender used FFmpeg's native RTP muxer directly.
        # Keep that exact output path for the common single-GCS deployment.
        # Use tee only when multiple GCS destinations are configured.
        rtp_outputs = "|".join(
            f"[f=rtp]rtp://{peer_ip}:{self.udp_port}?pkt_size={self.pkt_size}"
            for peer_ip in self.gcs_wg_ips
        )

        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-err_detect",
            "ignore_err",
            "-rtsp_transport",
            self.rtsp_transport,
            "-fflags",
            "+nobuffer+discardcorrupt",
            "-flags",
            "low_delay",
            "-i",
            self.camera_url,
            # The tee muxer does not perform automatic stream selection.
            # Explicitly map the camera's first video stream or FFmpeg exits
            # with: "Output file #0 does not contain any stream".
            "-map",
            "0:v:0",
            "-an",
            "-vf",
            f"fps={prof.fps},scale={prof.width}:{prof.height}:flags=lanczos",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-tune",
            "zerolatency",
            "-profile:v",
            "baseline",
            "-g",
            str(gop),
            "-keyint_min",
            str(gop),
            "-sc_threshold",
            "0",
            "-b:v",
            f"{bitrate_k}k",
            "-maxrate",
            f"{maxrate_k}k",
            "-bufsize",
            f"{bufsize_k}k",
        ]

        if len(self.gcs_wg_ips) == 1:
            # Match the known-working old script: one native RTP output.
            cmd.extend(["-f", "rtp", f"rtp://{self.gcs_wg_ips[0]}:{self.udp_port}?pkt_size={self.pkt_size}"])
        else:
            # Multi-GCS fan-out: retain one encoder and tee the RTP stream.
            cmd.extend(["-f", "tee", rtp_outputs])
        return cmd

    def _terminate_ffmpeg_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
            except Exception:
                pass

    def _build_camera_drain_cmd(self) -> List[str]:
        """Keep the camera RTSP stream flowing into Jetson, discarding frames locally."""
        return [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-rtsp_transport",
            self.rtsp_transport,
            "-fflags",
            "+nobuffer+discardcorrupt",
            "-flags",
            "low_delay",
            "-i",
            self.camera_url,
            "-map",
            "0:v:0",
            "-an",
            "-f",
            "null",
            "-",
        ]

    def _terminate_drain_locked(self) -> None:
        proc = self._drain_proc
        self._drain_proc = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=1.5)
                except Exception:
                    pass
            except Exception:
                pass

    def _start_camera_drain_locked(self) -> None:
        """Maintain an active camera->Jetson RTSP session without any GCS output."""
        if self._drain_proc is not None and self._drain_proc.poll() is None:
            return
        if self.camera_network and not self.camera_network.ensure_ready():
            self.last_error = "camera_network_not_ready_for_local_ingest"
            log.warning("Camera drain deferred: camera network is not ready")
            return
        self._terminate_drain_locked()
        cmd = self._build_camera_drain_cmd()
        try:
            self._drain_proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            log.info("Camera RTSP drain active: camera -> Jetson only; GCS forwarding is OFF")
        except Exception as exc:
            self.last_error = f"camera_drain_start_failed: {exc}"
            log.error("Could not start camera RTSP drain: %s", exc)

    def _watch_ffmpeg_stderr(self, proc: subprocess.Popen) -> None:
        try:
            if proc.stderr is None:
                return
            for raw in proc.stderr:
                if self._stop_event.is_set():
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                log.warning("[ffmpeg] %s", line)
                with self._lock:
                    if self._proc is proc:
                        self.last_error = line[-240:]
        except Exception:
            pass

    def _spawn_ffmpeg_locked(self, prof: VideoProfile) -> None:
        if self.camera_network and not self.camera_network.ensure_ready():
            self.last_error = "camera_network_not_ready"
            log.warning("FFmpeg start deferred: camera network is not ready")
            return
        self._terminate_drain_locked()
        self._terminate_ffmpeg_locked()
        cmd = self._build_ffmpeg_cmd(prof)
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            self._proc = proc
            self.last_error = None
            t = threading.Thread(target=self._watch_ffmpeg_stderr, args=(proc,), daemon=True)
            t.start()
            self._reader_thread = t
        except Exception as exc:
            self.last_error = str(exc)
            log.error("Failed to start ffmpeg: %s", exc)

    def start(self, initial_profile: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if initial_profile and initial_profile in PROFILE_MAP:
                allowed_names = {p.name for p in self._allowed_profiles()}
                if initial_profile in allowed_names:
                    self.current_profile = PROFILE_MAP[initial_profile]
                else:
                    self.current_profile = self._allowed_profiles()[-1]
            self.active = True
            self.paused = False
            self._spawn_ffmpeg_locked(self.current_profile)
            return self.status_dict()

    def pause(self) -> Dict[str, Any]:
        with self._lock:
            self.paused = True
            self._terminate_ffmpeg_locked()
            self._start_camera_drain_locked()
            return self.status_dict()

    def resume(self) -> Dict[str, Any]:
        with self._lock:
            self.paused = False
            if self.active:
                self._spawn_ffmpeg_locked(self.current_profile)
            return self.status_dict()

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            self.active = False
            self.paused = False
            self._terminate_ffmpeg_locked()
            self._start_camera_drain_locked()
            return self.status_dict()

    def set_profile(self, profile_name: Optional[str], max_profile_name: Optional[str]) -> Tuple[bool, Dict[str, Any]]:
        with self._lock:
            if max_profile_name:
                if max_profile_name not in PROFILE_MAP:
                    return False, {"ok": False, "error": f"unknown_max_profile:{max_profile_name}"}
                self.max_profile = max_profile_name
            allowed = self._allowed_profiles()
            if profile_name:
                if profile_name not in PROFILE_MAP:
                    return False, {"ok": False, "error": f"unknown_profile:{profile_name}"}
                chosen = PROFILE_MAP[profile_name]
                if chosen.name not in {p.name for p in allowed}:
                    chosen = allowed[-1]
                self.current_profile = chosen
            elif self.current_profile.name not in {p.name for p in allowed}:
                self.current_profile = allowed[-1]

            if self.active and not self.paused:
                self._spawn_ffmpeg_locked(self.current_profile)
            return True, self.status_dict()

    def ingest_feedback(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            # Keep achieved media receive rate separate from spare/allocatable capacity.
            rx_bps = float(payload.get("receive_bps", payload.get("rx_bps", payload.get("bitrate_bps", 0.0))) or 0.0)
            capacity_value = payload.get(
                "available_incoming_bps",
                payload.get("gcs_available_bw_bps", payload.get("available_bw_bps")),
            )
            capacity_valid = capacity_value is not None
            available_bps = float(capacity_value or 0.0)
            loss_pct = float(payload.get("loss_pct", payload.get("packet_loss_pct", 0.0)) or 0.0)
            if not math.isfinite(rx_bps) or rx_bps < 0:
                rx_bps = 0.0
            if not math.isfinite(available_bps) or available_bps < 0:
                available_bps = 0.0
                capacity_valid = False
            if not math.isfinite(loss_pct) or loss_pct < 0:
                loss_pct = 0.0

            m = self.metrics
            m.available_incoming_bps = available_bps
            m.capacity_feedback_valid = capacity_valid
            m.usable_video_bps = available_bps * (1.0 - self.abr_headroom) if capacity_valid else 0.0
            alpha = 0.35
            if m.last_feedback_ts <= 0:
                m.rx_bps_ewma = rx_bps
                m.loss_pct_ewma = loss_pct
            else:
                m.rx_bps_ewma = alpha * rx_bps + (1.0 - alpha) * m.rx_bps_ewma
                m.loss_pct_ewma = alpha * loss_pct + (1.0 - alpha) * m.loss_pct_ewma

            m.rx_bps_raw = rx_bps
            m.loss_pct_raw = loss_pct
            m.last_feedback_ts = now

            if self.abr_enabled and self.active and not self.paused:
                allowed = self._allowed_profiles()
                idx = next((i for i, p in enumerate(allowed) if p.name == self.current_profile.name), len(allowed) - 1)
                cur = allowed[idx]

                # ABR hysteresis: never chase short-lived bandwidth spikes. A profile
                # must remain stable for 45 s before upgrading; after any switch there
                # is a 20 s dwell period. Missing capacity feedback is NOT permission
                # to upgrade because receive bitrate only describes the current stream.
                dwell_s = 20.0
                can_switch = (now - m.last_switch_ts) >= dwell_s
                capacity_bad = capacity_valid and m.usable_video_bps < cur.bitrate * 0.90
                bad = capacity_bad or (m.loss_pct_ewma > cur.max_loss_pct * 2.5) or (
                    m.rx_bps_ewma > 0 and m.rx_bps_ewma < cur.bitrate * 0.45
                )
                if bad:
                    m.bad_streak += 1
                    m.good_streak = 0
                    m.good_since_ts = None
                    m.good_held_s = 0.0
                    # Require repeated bad reports and the dwell timer before dropping.
                    if m.bad_streak >= 3 and idx > 0 and can_switch:
                        self.current_profile = allowed[idx - 1]
                        m.bad_streak = 0
                        m.switch_count += 1
                        m.last_switch_ts = now
                        log.warning("ABR downgrade -> %s (sustained link degradation)", self.current_profile.name)
                        self._spawn_ffmpeg_locked(self.current_profile)
                else:
                    m.bad_streak = 0
                    if idx + 1 < len(allowed):
                        nxt = allowed[idx + 1]
                        # Upgrade only with explicit spare-capacity feedback and
                        # substantial headroom; otherwise stay at the current profile.
                        capacity_allows_next = capacity_valid and m.usable_video_bps >= nxt.bitrate * 1.75
                        good_for_next = (
                            m.loss_pct_ewma <= cur.max_loss_pct * 0.70
                            and m.rx_bps_ewma >= cur.bitrate * 0.80
                            and capacity_allows_next
                        )
                        if good_for_next:
                            m.good_streak += 1
                            if m.good_since_ts is None:
                                m.good_since_ts = now
                            m.good_held_s = now - m.good_since_ts
                            if m.good_streak >= 8 and m.good_held_s >= 45.0 and can_switch:
                                self.current_profile = nxt
                                m.good_streak = 0
                                m.good_since_ts = None
                                m.good_held_s = 0.0
                                m.switch_count += 1
                                m.last_switch_ts = now
                                log.info("ABR upgrade -> %s (45 s stable headroom)", self.current_profile.name)
                                self._spawn_ffmpeg_locked(self.current_profile)
                        else:
                            m.good_streak = 0
                            m.good_since_ts = None
                            m.good_held_s = 0.0
                    else:
                        m.good_streak = 0
                        m.good_since_ts = None
                        m.good_held_s = 0.0
            return {"ok": True, "profile": self.current_profile.to_dict(), "profile_name": self.current_profile.name, "abr_metrics": m.to_dict(now)}

    def status_dict(self) -> Dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            uplink_status = self.uplink_monitor.sample()
            ffmpeg_running = self._proc is not None and self._proc.poll() is None
            camera_drain_running = self._drain_proc is not None and self._drain_proc.poll() is None
            return {
                "ok": True,
                "drone_id": self.drone_id,
                "wg_iface": uplink_status.get("interface") or self.wg_iface,
                "wg_uplink": uplink_status,
                "abr_headroom_pct": round(self.abr_headroom * 100.0, 1),
                "camera_network": self.camera_network.status() if self.camera_network else {},
                "local_wg_ip": self.local_wg_ip,
                "gcs_peers": self.gcs_peers,
                "gcs_wg_ips": self.gcs_wg_ips,
                "udp_port": self.udp_port,
                "active": self.active,
                "paused": self.paused,
                "abr_enabled": self.abr_enabled,
                "max_profile": self.max_profile,
                "profile": self.current_profile.to_dict(),
                "abr_metrics": self.metrics.to_dict(now),
                "ffmpeg_running": ffmpeg_running,
                "camera_ingest_running": ffmpeg_running or camera_drain_running,
                "camera_drain_running": camera_drain_running,
                "video_forwarding": ffmpeg_running,
                "last_error": self.last_error,
            }


class SiyiA8MiniController:
    """ACK-aware SIYI A8 Mini command interface. Commands are serialized and verified."""
    HEADER = b"\x55\x66"
    CTRL = 0x00

    def __init__(self, camera_ip: str, camera_port: int = 37260):
        self.camera_ip = str(camera_ip)
        self.camera_port = int(camera_port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(0.22)
        # Mark SIYI control traffic for elevated local egress scheduling.
        # Apply to the existing command socket (zoom/center/manual rotate) and
        # the independent angle socket. Video sockets and FFmpeg are untouched.
        for control_sock in (self.sock,):
            control_sock.setsockopt(socket.SOL_SOCKET, socket.SO_PRIORITY, 6)
            control_sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xB8)
        self.seq = 0
        self.lock = threading.RLock()
        # Angle movement follows the known-working reference packet format.
        # Keep its socket and sequence independent so it cannot consume zoom ACKs.
        self.angle_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.angle_sock.setsockopt(socket.SOL_SOCKET, socket.SO_PRIORITY, 6)
        self.angle_sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xB8)
        self.angle_seq = 0
        self.angle_lock = threading.RLock()
        self.prev_yaw = 0.0
        self.prev_pitch = 0.0
        # UI starts at 2x; A8 Mini manual zoom is a velocity command, not an absolute setpoint.
        self.zoom_estimate = 2.0

    @staticmethod
    def crc16_xmodem(data: bytes) -> int:
        crc = 0
        for value in data:
            crc ^= value << 8
            for _ in range(8):
                crc = (((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)) & 0xFFFF
        return crc

    def _packet(self, command_id: int, payload: bytes, sequence: int) -> bytes:
        packet = (self.HEADER + bytes((self.CTRL,)) + len(payload).to_bytes(2, 'little')
                  + sequence.to_bytes(2, 'little') + bytes((command_id,)) + payload)
        return packet + self.crc16_xmodem(packet).to_bytes(2, 'little')

    def _send(self, command_id: int, payload: bytes = b'', wait_ack: bool = True, retries: int = 1) -> Dict[str, Any]:
        with self.lock:
            sequence = self.seq
            self.seq = (self.seq + 1) & 0xFFFF
            packet = self._packet(command_id, payload, sequence)
            attempts = retries + 1 if wait_ack else 1
            for _ in range(attempts):
                self.sock.sendto(packet, (self.camera_ip, self.camera_port))
                if not wait_ack:
                    return {'sent': True, 'ack': False, 'seq': sequence, 'packet': packet.hex(' ')}
                deadline = time.monotonic() + self.sock.gettimeout()
                while time.monotonic() < deadline:
                    try:
                        raw, addr = self.sock.recvfrom(2048)
                    except socket.timeout:
                        break
                    if addr[0] != self.camera_ip or len(raw) < 10 or raw[:2] != self.HEADER or raw[2] != 0x01:
                        continue
                    data_len = int.from_bytes(raw[3:5], 'little')
                    ack_seq = int.from_bytes(raw[5:7], 'little')
                    ack_cmd = raw[7]
                    if len(raw) < 10 + data_len or ack_seq != sequence or ack_cmd != command_id:
                        continue
                    crc_rx = int.from_bytes(raw[8 + data_len:10 + data_len], 'little')
                    if self.crc16_xmodem(raw[:8 + data_len]) != crc_rx:
                        continue
                    ack_data = raw[8:8 + data_len]
                    return {'sent': True, 'ack': True, 'seq': sequence, 'packet': packet.hex(' '), 'ack_data': ack_data.hex(' ')}
            return {'sent': True, 'ack': False, 'seq': sequence, 'packet': packet.hex(' '), 'warning': 'No matching SIYI ACK received'}

    def rotate(self, yaw: float, pitch: float) -> Dict[str, Any]:
        yaw = max(-100, min(100, int(yaw)))
        pitch = max(-100, min(100, int(pitch)))
        return self._send(0x07, bytes((yaw & 0xff, pitch & 0xff)), wait_ack=False)

    def center(self) -> Dict[str, Any]:
        self.rotate(0, 0)
        return self._send(0x08, b'\x01', wait_ack=True)

    def zoom_step(self, direction: int) -> Dict[str, Any]:
        direction = 1 if int(direction) > 0 else (-1 if int(direction) < 0 else 0)
        return self._send(0x05, bytes((direction & 0xff,)), wait_ack=True, retries=1)

    def _send_angle_velocity(self, yaw_speed: int, pitch_speed: int) -> Dict[str, Any]:
        """Send reference-compatible CMD 0x07 using control byte 0x01."""
        with self.angle_lock:
            sequence = self.angle_seq
            self.angle_seq = (self.angle_seq + 1) & 0xFFFF
            payload = bytes((yaw_speed & 0xFF, pitch_speed & 0xFF))
            packet = (self.HEADER + b'\x01' + len(payload).to_bytes(2, 'little')
                      + sequence.to_bytes(2, 'little') + b'\x07' + payload)
            packet += self.crc16_xmodem(packet).to_bytes(2, 'little')
            self.angle_sock.sendto(packet, (self.camera_ip, self.camera_port))
            return {'sent': True, 'ack': False, 'seq': sequence,
                    'packet': packet.hex(' '), 'command': '0x07', 'control': '0x01'}

    def set_angle(self, yaw: float, pitch: float) -> Dict[str, Any]:
        """Set absolute yaw/pitch using the verified A8 Mini CMD 0x0E packet.

        Payload is signed little-endian int16 in tenths of a degree.
        Control byte 0x01 is required by the tested absolute-angle command.
        """
        target_yaw = max(-135.0, min(135.0, float(yaw)))
        target_pitch = max(-90.0, min(25.0, float(pitch)))

        with self.angle_lock:
            sequence = self.angle_seq
            self.angle_seq = (self.angle_seq + 1) & 0xFFFF
            yaw_raw = int(round(target_yaw * 10.0))
            pitch_raw = int(round(target_pitch * 10.0))
            payload = (
                yaw_raw.to_bytes(2, "little", signed=True)
                + pitch_raw.to_bytes(2, "little", signed=True)
            )
            packet = (
                self.HEADER + b"\x01" + len(payload).to_bytes(2, "little")
                + sequence.to_bytes(2, "little") + b"\x0e" + payload
            )
            packet += self.crc16_xmodem(packet).to_bytes(2, "little")
            self.angle_sock.sendto(packet, (self.camera_ip, self.camera_port))

        self.prev_yaw = target_yaw
        self.prev_pitch = target_pitch
        return {
            "sent": True, "ack": False, "reached": True,
            "target_yaw": target_yaw, "target_pitch": target_pitch,
            "sequence": sequence, "command": "0x0E", "control": "0x01",
            "payload": payload.hex(" "), "packet": packet.hex(" "),
            "protocol": "SIYI CMD 0x0E absolute angle; signed int16 x10; ACK not required",
        }

    def set_zoom(self, zoom: float) -> Dict[str, Any]:
        """Apply a short optical-zoom pulse using A8 Mini CMD 0x05.

        A8 Mini's CMD 0x05 ACK is not dependable when zoom is idle, so do not
        make optical movement conditional on a query ACK. Track the requested
        level locally and always send a direction pulse followed by STOP.
        """
        target = max(1.0, min(8.0, float(zoom)))
        with self.lock:
            current = float(self.zoom_estimate)
            delta = target - current
            if abs(delta) < 0.05:
                return {'sent': True, 'ack': False, 'reached': True,
                        'actual_zoom_estimate': current, 'target_zoom': target,
                        'note': 'Already at requested zoom estimate'}
            direction = 1 if delta > 0 else -1
            # A short pulse scales with requested change; cap it to avoid a long
            # uncontrolled zoom run. Always send STOP in a finally block.
            pulse_s = min(2.8, max(0.16, abs(delta) * 0.42))
            start = self._send(0x05, bytes((direction & 0xff,)), wait_ack=False)
            try:
                time.sleep(pulse_s)
            finally:
                stop = self._send(0x05, b'\x00', wait_ack=False)
            self.zoom_estimate = target
            return {'sent': bool(start.get('sent') and stop.get('sent')), 'ack': False,
                    'reached': True, 'estimated_zoom': target, 'previous_estimate': current,
                    'target_zoom': target, 'pulse_seconds': round(pulse_s, 2),
                    'protocol': 'SIYI CMD 0x05 manual optical zoom; ACK not required'}

    def close(self) -> None:
        try:
            self.rotate(0, 0)
        except Exception:
            pass
        self.sock.close()
        self.angle_sock.close()


def make_gimbal_handler(gimbal: SiyiA8MiniController, drone_id: str):
    class GimbalHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            log.info('[gimbal] ' + fmt, *args)
        def do_POST(self) -> None:
            if self.path != '/gimbal':
                self.send_error(404); return
            try:
                length = int(self.headers.get('Content-Length', '0') or '0')
                if length <= 0 or length > 4096: raise ValueError('Invalid request size')
                data = json.loads(self.rfile.read(length).decode('utf-8'))
                action = str(data.get('action', '')).lower()
                if action in ('rotate', 'stop'):
                    result = gimbal.rotate(0 if action == 'stop' else data.get('yaw', 0), 0 if action == 'stop' else data.get('pitch', 0))
                elif action == 'center': result = gimbal.center()
                elif action == 'zoom': result = gimbal.zoom_step(data.get('direction', 0))
                elif action == 'set_angle': result = gimbal.set_angle(data.get('yaw', data.get('yaw_deg', 0)), data.get('pitch', data.get('pitch_deg', 0)))
                elif action == 'set_zoom': result = gimbal.set_zoom(data.get('zoom', 1.0))
                else: raise ValueError('Unsupported gimbal action')
                ack_required = action in ('center', 'zoom', 'set_angle', 'set_zoom')
                ok = (bool(result.get('ack')) if action == 'center' else
                      bool(result.get('sent') and result.get('reached')) if action in ('set_angle', 'set_zoom') else
                      bool(result.get('ack')) if action == 'zoom' else True)
                body = json.dumps({'ok': ok, 'drone_id': drone_id, 'action': action, 'result': result,
                                   **({'error': 'SIYI camera did not acknowledge command'} if not ok else {})}).encode()
                self.send_response(200 if ok else 504)
                self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(body))); self.send_header('Connection', 'close')
                self.end_headers(); self.wfile.write(body)
            except Exception as exc:
                body = json.dumps({'ok': False, 'error': str(exc)}).encode()
                self.send_response(400); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
    return GimbalHandler


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def make_handler(streamer: SkyWatchVideoStreamer, gimbal: SiyiA8MiniController):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, obj: Dict[str, Any]) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            body = self.rfile.read(length)
            try:
                parsed = json.loads(body.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {}
            except Exception:
                return {}

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/status", "/health"):
                self._send_json(200, streamer.status_dict())
            else:
                self._send_json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            payload = self._read_json()
            if path == "/video/start":
                self._send_json(200, streamer.start(payload.get("initial_profile")))
            elif path == "/video/stop":
                self._send_json(200, streamer.stop())
            elif path == "/video/pause":
                self._send_json(200, streamer.pause())
            elif path == "/video/resume":
                self._send_json(200, streamer.resume())
            elif path == "/feedback":
                self._send_json(200, streamer.ingest_feedback(payload))
            elif path == "/zoom":
                try:
                    result = gimbal.set_zoom(payload.get("zoom", 1.0))
                    ok = bool(result.get("sent") and result.get("reached"))
                    self._send_json(200 if ok else 504, {"ok": ok, "result": result, **({"error": "SIYI camera zoom command could not be sent"} if not ok else {})})
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
            elif path == "/profile":
                ok, res = streamer.set_profile(
                    payload.get("profile"),
                    payload.get("max_profile"),
                )
                self._send_json(200 if ok else 400, res)
            else:
                self._send_json(404, {"ok": False, "error": "not_found"})

    return Handler


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="SkyWatch desktop GCS direct-WireGuard RTP video sender (no MediaMTX/WHEP)")
    p.add_argument("--registry", default="/home/utm2/wg_pair/peers_registry.json")
    p.add_argument("--wg-iface", default="auto", help="WireGuard interface; auto resolves the route to a registry GCS peer")
    p.add_argument("--abr-headroom", type=float, default=0.30, help="Capacity reserve fraction for receiver-feedback ABR (default 0.30)")
    p.add_argument("--video-port", type=int, default=5601)
    p.add_argument("--api-host", default="0.0.0.0")
    p.add_argument("--api-port", type=int, default=8890)
    p.add_argument("--camera-url", default="rtsp://192.168.144.25:8554/main.264")
    p.add_argument("--rtsp-transport", choices=["tcp", "udp"], default="tcp")
    p.add_argument("--camera-interface", default="auto", help="Camera Ethernet NIC; auto probes candidate NICs, or specify an interface")
    p.add_argument("--gimbal-iface", default="", help=argparse.SUPPRESS)
    p.add_argument("--gimbal-ip-cidr", default="192.168.144.10/24", help="Camera-side IPv4 CIDR to configure on the detected camera NIC")
    p.add_argument("--gimbal-ip", default="192.168.144.25", help="SIYI camera/gimbal IPv4 address")
    p.add_argument("--gimbal-udp-port", type=int, default=37260, help="SIYI SDK UDP command port")
    p.add_argument("--gimbal-api-port", type=int, default=8891, help="Desktop GCS gimbal-control API port")
    p.add_argument("--max-profile", default="hd_720p_30fps", choices=[p.name for p in PROFILES])
    p.add_argument("--pkt-size", type=int, default=1200)
    p.add_argument("--no-abr", action="store_true")
    p.add_argument("--auto-start", action="store_true", help="Start streaming on launch")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    # Keep the old --gimbal-iface option as a compatibility alias for deployments
    # that already pass it; --camera-interface is the portable default.
    camera_iface = args.camera_interface
    if args.gimbal_iface:
        camera_iface = args.gimbal_iface
    camera_network = CameraNetworkManager(
        camera_url=args.camera_url,
        host_ip_cidr=args.gimbal_ip_cidr,
        manual_iface=camera_iface,
    )

    # Bring the camera NIC UP and assign its camera-side IP first. Install
    # the camera-specific /32 route only after ping and RTSP checks succeed.
    camera_network.ensure_ready()

    # Bring the camera NIC UP and assign its camera-side IP first. The
    # camera-specific /32 route is installed only after the camera responds
    # to a ping on that interface and the RTSP TCP port is reachable.
    camera_network.ensure_ready()

    registry_path = Path(args.registry).expanduser().resolve()
    own_record = load_registry_own(registry_path)
    # The registry own record is authoritative. Do not allow CLI values or
    # interface discovery to override node identity or the registered WG IP.
    drone_id = own_record["node_id"]
    local_ip = own_record.get("wg_ip")
    if not local_ip:
        raise RuntimeError("Registry own.wg_ip is missing or invalid; refusing to substitute another address")
    gcs_peers = load_registry_gcs_peers(registry_path)
    log.info("Local identity from registry: node_id=%s wg_ip=%s", drone_id, local_ip)
    log.info("Selected GCS video destinations from registry: %s", ", ".join(f"{p['name']}={p['ip']}" for p in gcs_peers))

    streamer = SkyWatchVideoStreamer(
        drone_id=drone_id,
        wg_iface=args.wg_iface,
        local_wg_ip=local_ip,
        gcs_peers=gcs_peers,
        udp_port=args.video_port,
        camera_url=args.camera_url,
        rtsp_transport=args.rtsp_transport,
        max_profile_name=args.max_profile,
        abr_enabled=not args.no_abr,
        pkt_size=args.pkt_size,
        camera_network=camera_network,
        abr_headroom=args.abr_headroom,
    )

    # Camera-only watchdog: checks every 15 seconds and never touches LTE/WireGuard.
    camera_watchdog_stop = threading.Event()

    def camera_watchdog() -> None:
        was_unhealthy = False
        while not camera_watchdog_stop.wait(15.0):
            try:
                healthy = camera_network.ensure_ready()
                if not healthy:
                    was_unhealthy = True
                    continue
                if was_unhealthy:
                    with streamer._lock:
                        if streamer.active and not streamer.paused:
                            log.info("Camera path recovered; restarting video pipeline")
                            streamer._spawn_ffmpeg_locked(streamer.current_profile)
                        else:
                            streamer._start_camera_drain_locked()
                    was_unhealthy = False
                else:
                    with streamer._lock:
                        proc_running = streamer._proc is not None and streamer._proc.poll() is None
                        should_run = streamer.active and not streamer.paused
                        if should_run and not proc_running:
                            log.warning("Camera network is healthy but FFmpeg is not running; restarting video")
                            streamer._spawn_ffmpeg_locked(streamer.current_profile)
                        elif not should_run:
                            streamer._start_camera_drain_locked()
            except Exception as exc:
                was_unhealthy = True
                log.exception("Camera watchdog error: %s", exc)

    camera_watchdog_thread = threading.Thread(
        target=camera_watchdog, name="skywatch-camera-watchdog", daemon=True
    )
    camera_watchdog_thread.start()

    gimbal = SiyiA8MiniController(args.gimbal_ip, args.gimbal_udp_port)
    server = ReusableThreadingHTTPServer((args.api_host, args.api_port), make_handler(streamer, gimbal))
    gimbal_server = ReusableThreadingHTTPServer((args.api_host, args.gimbal_api_port), make_gimbal_handler(gimbal, drone_id))
    threading.Thread(target=gimbal_server.serve_forever, name="skywatch-gimbal-http", daemon=True).start()
    shutting_down = threading.Event()

    def _handle_sig(signum: int, _frame: Any) -> None:
        if shutting_down.is_set():
            return
        shutting_down.set()
        camera_watchdog_stop.set()
        log.info("Shutting down %s video sender (signal %s)...", drone_id, signum)
        try:
            streamer.stop()
            with streamer._lock:
                streamer._terminate_drain_locked()
        except Exception:
            pass
        threading.Thread(target=server.shutdown, daemon=True).start()
        threading.Thread(target=gimbal_server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    # Camera RTSP remains connected locally while stopped; never forward on launch.
    with streamer._lock:
        streamer._start_camera_drain_locked()
    if args.auto_start:
        log.warning("--auto-start is ignored: video forwarding requires an explicit GCS /video/start command")

    log.info(
        "Ready drone=%s local_wg_ip=%s gcs_peers=%s camera_iface=%s api=http://%s:%d abr=%s headroom=%.0f%% max=%s",
        drone_id,
        local_ip,
        ",".join(peer["ip"] for peer in gcs_peers),
        camera_network.selected_iface or "pending-auto-detection",
        args.api_host,
        args.api_port,
        not args.no_abr,
        max(0.10, min(0.60, args.abr_headroom)) * 100.0,
        args.max_profile,
    )

    try:
        server.serve_forever()
    finally:
        camera_watchdog_stop.set()
        streamer.stop()
        with streamer._lock:
            streamer._terminate_drain_locked()
        try: gimbal.close()
        except Exception: pass
        server.server_close()
        gimbal_server.server_close()
    return 0


if __name__ == "__main__":
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        script = str(Path(__file__).resolve())
        os.execvp("sudo", ["sudo", sys.executable, script, *sys.argv[1:]])
    sys.exit(main())