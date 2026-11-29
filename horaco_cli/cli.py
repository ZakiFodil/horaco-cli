#!/usr/bin/env python3
"""Fast, dependency-free CLI for Horaco / GoodTop ZX310S-8T2XS (MaxLinear MxL86282S) switches."""

from __future__ import annotations

import argparse
import hashlib
import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_HOST = "192.168.2.1"
DEFAULT_USER = "admin"
DEFAULT_PASSWORD = "admin"
DEFAULT_TIMEOUT = 10.0

# Exact port mapping from the switch firmware's js/portMappingRelationship.js (FW 1.0.0.6):
# SFP+ ports 9 and 10 are swapped between the physical front panel and the firmware JSON API.
UI_TO_FW_PORT: dict[int, int] = {
    0: 0,
    1: 1,
    2: 2,
    3: 3,
    4: 4,
    5: 5,
    6: 6,
    7: 7,
    8: 8,
    9: 10,
    10: 9,
}
FW_TO_UI_PORT: dict[int, int] = {v: k for k, v in UI_TO_FW_PORT.items()}

# Dynamic MAC table port mapping from portMappingRelationshipDynamicMacSingleConvert
MAC_FW_TO_UI_PORT: dict[int, int] = {
    1: 1,
    2: 2,
    3: 3,
    4: 4,
    5: 5,
    6: 6,
    7: 7,
    8: 8,
    9: 10,
    13: 9,
}

SPEED_ALIASES: dict[str, str] = {
    "auto": "Auto",
    "10h": "10Mbps Half",
    "10f": "10Mbps Full",
    "100h": "100Mbps Half",
    "100f": "100Mbps Full",
    "1000f": "1000Mbps Full",
    "1g": "1000Mbps Full",
    "2500f": "2500Mbps Full",
    "2.5g": "2500Mbps Full",
    "10gf": "10Gbps Full",
    "10g": "10Gbps Full",
}

STATE_ALIASES: dict[str, str] = {
    "enable": "Enable",
    "enabled": "Enable",
    "on": "Enable",
    "up": "Enable",
    "disable": "Disable",
    "disabled": "Disable",
    "off": "Disable",
    "down": "Disable",
}

FLOW_ALIASES: dict[str, str] = {
    "on": "On",
    "off": "Off",
}

LAG_MODES: dict[str, int] = {"static": 0, "lag": 1, "lacp": 2}
LAG_MODE_NAMES: dict[int, str] = {v: k.upper() for k, v in LAG_MODES.items()}
LACP_TIMEOUTS: dict[str, int] = {"short": 0, "long": 1}
LACP_TIMEOUT_NAMES: dict[int, str] = {0: "Short", 1: "Long"}
STP_MODES: dict[str, str] = {"stp": "0", "rstp": "1"}
STP_MODE_NAMES: dict[str, str] = {"0": "STP", "1": "RSTP"}


class HoracoError(RuntimeError):
    """Generic switch communication error."""


class HoracoAuthError(HoracoError):
    """Authentication failure or expired session."""


def ui_to_fw_port(port: int) -> int:
    if port not in UI_TO_FW_PORT:
        raise ValueError(f"Invalid port: {port} (expected 1..10)")
    return UI_TO_FW_PORT[port]


def fw_to_ui_port(port: int) -> int:
    if port not in FW_TO_UI_PORT:
        raise ValueError(f"Unknown firmware port: {port}")
    return FW_TO_UI_PORT[port]


def mac_fw_to_ui_port(port: int) -> int:
    return MAC_FW_TO_UI_PORT.get(port, port)


def parse_port_spec(spec: str) -> list[int]:
    """Parse '1', '1,3,9', or '2-4,10' into a sorted, deduplicated list of ports 1..10."""
    ports: set[int] = set()
    for part in spec.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            bounds = token.split("-", 1)
            start, end = int(bounds[0]), int(bounds[1])
            if start < 1 or end > 10 or start > end:
                raise ValueError(f"Invalid port range: {token} (expected 1..10)")
            ports.update(range(start, end + 1))
        else:
            p = int(token)
            if p < 1 or p > 10:
                raise ValueError(f"Invalid port: {p} (expected 1..10)")
            ports.add(p)
    if not ports:
        raise ValueError("No ports specified")
    return sorted(ports)


def build_port_vlan_payload(entries: list[dict[str, Any]]) -> dict[str, str]:
    """Build JSON payload matching the switch UI form serializer for port_vlan_cfg.json."""
    payload: dict[str, str] = {}
    for entry in entries:
        fw_p = ui_to_fw_port(int(entry["port"]))
        if entry["enabled"]:
            payload[f"checkbox_{fw_p}"] = "on"
            payload[f"fidName_{fw_p}"] = str(entry["pvid"])
        if entry["untag"]:
            payload[f"checkboxUntag_{fw_p}"] = "on"
        if entry["tag"]:
            payload[f"checkboxTag_{fw_p}"] = "on"
    return payload


def build_tag_vlan_payload(entries: list[dict[str, Any]]) -> dict[str, str]:
    """Build JSON payload matching the switch UI form serializer for tag_vlan_cfg.json."""
    payload: dict[str, str] = {}
    for entry in entries:
        if not entry["enabled"]:
            continue
        bp = int(entry["bp"])
        fw_p = ui_to_fw_port(int(entry["port"]))
        payload[f"bpCboxName_{bp}"] = "on"
        payload[f"vtypeName_{bp}"] = "1" if entry["double_tag"] else "0"
        payload[f"ppName_{bp}"] = str(fw_p)
        payload[f"brName_{bp}"] = str(entry["bridge"])
        payload[f"oVidName_{bp}"] = str(entry["outer_vid"])
        if entry["double_tag"]:
            payload[f"iVidName_{bp}"] = str(entry["inner_vid"])
    return payload


def build_lag_payload(system_priority: int, entries: list[dict[str, Any]]) -> dict[str, str]:
    """Build JSON payload matching the switch UI form serializer for port_trunk_cfg.json."""
    payload: dict[str, str] = {"system_priority": str(system_priority)}
    for entry in entries:
        fw_p = ui_to_fw_port(int(entry["port"]))
        mode = int(entry["mode"])
        payload[f"portTypeId_{fw_p}"] = str(mode)
        if mode == 1:
            payload[f"Port_{fw_p}_grpInd"] = str(entry["group"])
        elif mode == 2:
            payload[f"lacpTimeoutId_{fw_p}"] = str(entry["timeout"])
            payload[f"Port_{fw_p}_grpInd"] = str(entry["group"])
    return payload


def build_multipart_body(field_name: str, filename: str, content: bytes) -> tuple[bytes, str]:
    """Build a multipart/form-data payload using the Python standard library only."""
    boundary = f"----horaco-{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return body, f"multipart/form-data; boundary={boundary}"


class UrllibTransport:
    """Stdlib HTTP transport with cookie persistence."""

    def __init__(self, host: str, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.base_url = host if host.startswith(("http://", "https://")) else f"http://{host}"
        self.base_url = self.base_url.rstrip("/")
        self.timeout = timeout
        self.cookie_jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookie_jar)
        )

    def request(
        self,
        method: str,
        path: str,
        payload: Any = None,
        *,
        raw_body: bytes | None = None,
        content_type: str | None = None,
        timeout: float | None = None,
    ) -> bytes:
        url = f"{self.base_url}{path}"
        data: bytes | None = None
        headers: dict[str, str] = {}
        if raw_body is not None:
            data = raw_body
            if content_type:
                headers["Content-Type"] = content_type
        elif payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=timeout or self.timeout) as resp:
                return resp.read()
        except urllib.error.URLError as exc:
            raise HoracoError(f"Unable to reach {url}: {exc}") from exc


class HoracoClient:
    """Full HTTP JSON API client for Horaco / GoodTop ZX310S-8T2XS switches."""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        user: str = DEFAULT_USER,
        password: str = DEFAULT_PASSWORD,
        timeout: float = DEFAULT_TIMEOUT,
        transport: Any = None,
    ) -> None:
        self.host = host
        self.user = user
        self.password = password
        self.transport = transport or UrllibTransport(host, timeout=timeout)
        self._logged_in = False

    def login(self) -> None:
        u_md5 = hashlib.md5(self.user.encode("utf-8")).hexdigest()
        p_md5 = hashlib.md5(self.password.encode("utf-8")).hexdigest()
        raw = self.transport.request("GET", f"/authorize?loginusr={u_md5}&loginpwd={p_md5}")
        text = raw.decode("utf-8", errors="replace")
        if "login.html" in text:
            raise HoracoAuthError("Login failed (invalid username or password)")
        self._logged_in = True

    def _ensure_login(self) -> None:
        if not self._logged_in:
            self.login()

    def _get_json(self, path: str) -> dict[str, Any]:
        self._ensure_login()
        raw = self.transport.request("GET", path)
        text = raw.decode("utf-8", errors="replace").strip()
        if "login.html" in text:
            raise HoracoAuthError("Session expired")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise HoracoError(f"Non-JSON response on {path}: {text[:120]}") from exc

    def _post_json(self, path: str, payload: dict[str, Any], *, allow_json_success: bool = False) -> Any:
        self._ensure_login()
        raw = self.transport.request("POST", path, payload=payload)
        text = raw.decode("utf-8", errors="replace").strip()
        if "login.html" in text:
            raise HoracoAuthError("Session expired")
        if text == "":
            return None
        if allow_json_success:
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict) and parsed.get("alert_msg") == "Success":
                    return parsed
            except json.JSONDecodeError:
                pass
        raise HoracoError(f"Request failed on {path}: {text[:200]}")

    # --- System ---

    def get_status(self) -> dict[str, Any]:
        return self._get_json("/status.json")

    def set_description(self, description: str) -> None:
        if not description or len(description) > 16:
            raise ValueError("Description must be 1 to 16 characters")
        self._post_json("/set_des.json", {"input_des": description})

    def get_network_settings(self) -> dict[str, Any]:
        return self._get_json("/network_settings.json")

    def set_ipv4(self, *, ip: str, netmask: str, gateway: str, dhcp: bool) -> None:
        self._post_json(
            "/network_settings_ipv4.json",
            {
                "input_ip": ip,
                "input_netmask": netmask,
                "input_gateway": gateway,
                "dhcp_enable": "1" if dhcp else "0",
            },
            allow_json_success=True,
        )

    def set_ipv6(self, *, ip: str, prefix: int, gateway: str, dhcp: bool) -> None:
        self._post_json(
            "/network_settings_ipv6.json",
            {
                "input_ip_v6": ip,
                "input_ipv6_pf": str(prefix),
                "input_gateway_v6": gateway,
                "dhcp_enable_v6": "1" if dhcp else "0",
            },
            allow_json_success=True,
        )

    def set_password(self, username: str, new_password: str) -> None:
        u_md5 = hashlib.md5(username.encode("utf-8")).hexdigest()
        p_md5 = hashlib.md5(new_password.encode("utf-8")).hexdigest()
        self._post_json("/user_ac_cfg.json", {"usr": u_md5, "new_pwd": p_md5})

    def reboot(self) -> None:
        self._ensure_login()
        try:
            self.transport.request("POST", "/system_reboot.json", payload={})
        except HoracoError:
            pass

    def factory_reset(self) -> None:
        self._ensure_login()
        try:
            self.transport.request("POST", "/factory_reset.json", payload={})
        except HoracoError:
            pass

    # --- Ports & Statistics ---

    def get_ports(self) -> list[dict[str, Any]]:
        settings = self._get_json("/port_setting_load.json")
        stats = self._get_json("/port_statistics.json")
        port_num = int(settings.get("PortNum", 10))
        rows: list[dict[str, Any]] = []
        for ui_p in range(1, port_num + 1):
            fw_p = ui_to_fw_port(ui_p)
            s = settings.get(f"Port_{fw_p}", {})
            st = stats.get(f"Port_{fw_p}", {})
            rows.append(
                {
                    "port": ui_p,
                    "media": "SFP+" if ui_p >= 9 else "2.5G",
                    "admin": s.get("Port_Status", ""),
                    "link": s.get("Spd_Duplex_Actual", st.get("Link_Status", "")),
                    "speed_cfg": s.get("Spd_Duplex_Cfg", ""),
                    "flow_cfg": s.get("Flow_Ctrl_Cfg", ""),
                    "flow_actual": s.get("Flow_Ctrl_Actual", ""),
                    "tx_good": int(st.get("TxGoodPkt", 0)),
                    "tx_bad": int(st.get("TxBadPkt", 0)),
                    "rx_good": int(st.get("RxGoodPkt", 0)),
                    "rx_bad": int(st.get("RxBadPkt", 0)),
                }
            )
        return rows

    def set_ports(
        self,
        ports: list[int],
        *,
        state: str,
        speed: str,
        flow: str,
        save: bool = False,
    ) -> None:
        fw_ports = [str(ui_to_fw_port(p)) for p in ports]
        self._post_json(
            "/apply_user_port_setting.json",
            {
                "port_sts": state,
                "port_spd_duplex": speed,
                "flow_ctrl": flow,
                "port_num": len(fw_ports),
                "port_list": fw_ports,
            },
        )
        if save:
            self._post_json("/save_user_port_setting.json", {})

    def clear_statistics(self) -> dict[str, Any]:
        return self._get_json("/clear_statistics.json")

    # --- VLANs ---

    def get_port_vlans(self) -> list[dict[str, Any]]:
        data = self._get_json("/port_vlan_cfg.json")
        total = int(data.get("totBports", 10))
        rows: list[dict[str, Any]] = []
        for ui_p in range(1, total + 1):
            fw_p = ui_to_fw_port(ui_p)
            item = data.get(f"Port_{fw_p}", {})
            rows.append(
                {
                    "port": ui_p,
                    "enabled": item.get(f"bpEn_{fw_p}") == "1",
                    "pvid": int(item.get(f"bpVid_{fw_p}", 0)),
                    "untag": item.get(f"untag_{fw_p}") == "1",
                    "tag": item.get(f"tag_{fw_p}") == "1",
                }
            )
        return rows

    def set_port_vlan(
        self,
        port: int,
        *,
        enabled: bool | None = None,
        pvid: int | None = None,
        untag: bool | None = None,
        tag: bool | None = None,
        save: bool = False,
    ) -> list[dict[str, Any]]:
        entries = self.get_port_vlans()
        target = next((e for e in entries if e["port"] == port), None)
        if target is None:
            raise ValueError(f"Port not found: {port}")
        if enabled is not None:
            target["enabled"] = enabled
        if pvid is not None:
            target["pvid"] = pvid
        if untag is not None:
            target["untag"] = untag
        if tag is not None:
            target["tag"] = tag
        payload = build_port_vlan_payload(entries)
        self._post_json("/port_vlan_cfg.json", payload)
        if save:
            self._post_json("/save_port_vlan_map.json", {})
        return entries

    def get_tag_vlans(self) -> list[dict[str, Any]]:
        data = self._get_json("/tag_vlan_cfg.json")
        total = int(data.get("totBps", 0))
        rows: list[dict[str, Any]] = []
        for i in range(total):
            item = data.get(f"bP_{i}", {})
            fw_p = int(item.get(f"pP_{i}", 0))
            rows.append(
                {
                    "bp": i,
                    "enabled": item.get(f"TBVEn_{i}") == "1",
                    "double_tag": item.get(f"tT_{i}") == "1",
                    "port": fw_to_ui_port(fw_p) if fw_p in FW_TO_UI_PORT else fw_p,
                    "bridge": int(item.get(f"bR_{i}", 0)),
                    "outer_vid": int(item.get(f"oVid_{i}", 0)),
                    "inner_vid": int(item.get(f"iVid_{i}", 0)),
                }
            )
        return rows

    def add_tag_vlan(
        self,
        *,
        port: int,
        outer_vid: int,
        bridge: int | None = None,
        double_tag: bool = False,
        inner_vid: int = 0,
        save: bool = False,
    ) -> dict[str, Any]:
        entries = self.get_tag_vlans()
        slot = next((e for e in entries if not e["enabled"]), None)
        if slot is None:
            raise HoracoError("No free Tag VLAN slot available on switch")
        slot["enabled"] = True
        slot["double_tag"] = double_tag
        slot["port"] = port
        slot["bridge"] = bridge if bridge is not None else outer_vid
        slot["outer_vid"] = outer_vid
        slot["inner_vid"] = inner_vid if double_tag else 0
        payload = build_tag_vlan_payload(entries)
        self._post_json("/tag_vlan_cfg.json", payload)
        if save:
            self._post_json("/save_tag_vlan_map.json", {})
        return slot

    def delete_tag_vlan(
        self,
        *,
        bp: int | None = None,
        port: int | None = None,
        vid: int | None = None,
        save: bool = False,
    ) -> int:
        entries = self.get_tag_vlans()
        removed = 0
        for e in entries:
            if not e["enabled"]:
                continue
            match_bp = bp is not None and e["bp"] == bp
            match_pv = port is not None and vid is not None and e["port"] == port and e["outer_vid"] == vid
            if match_bp or match_pv:
                e["enabled"] = False
                removed += 1
        if removed == 0:
            raise HoracoError("No matching Tag VLAN entry found")
        payload = build_tag_vlan_payload(entries)
        self._post_json("/tag_vlan_cfg.json", payload)
        if save:
            self._post_json("/save_tag_vlan_map.json", {})
        return removed

    # --- Loop Detection ---

    def get_loop_detection(self) -> list[dict[str, Any]]:
        cfg = self._get_json("/port_lock_cfg.json")
        status = self._get_json("/port_loop_status.json")
        port_num = int(cfg.get("PortNum", 10))
        rows: list[dict[str, Any]] = []
        for ui_p in range(1, port_num + 1):
            fw_p = ui_to_fw_port(ui_p)
            item = cfg.get(f"Port_{fw_p}", {})
            rows.append(
                {
                    "port": ui_p,
                    "enabled": item.get(f"Locken_{fw_p}") == "1",
                    "loop_detected": status.get(f"Violdetd_{fw_p}", "0") == "1",
                }
            )
        return rows

    def set_loop_detection(self, *, enable: list[int] | None = None, disable: list[int] | None = None) -> None:
        current = self.get_loop_detection()
        en_set = set(enable or [])
        dis_set = set(disable or [])
        payload: dict[str, str] = {}
        for row in current:
            p = row["port"]
            active = row["enabled"]
            if p in en_set:
                active = True
            if p in dis_set:
                active = False
            if active:
                payload[f"psel_cbox{ui_to_fw_port(p)}"] = "on"
        self._post_json("/port_lock_cfg.json", payload)

    # --- STP / RSTP ---

    def get_stp(self) -> dict[str, Any]:
        data = self._get_json("/stp.json")
        port_num = int(data.get("num_ports", 10))
        ports: list[dict[str, Any]] = []
        for ui_p in range(1, port_num + 1):
            fw_p = ui_to_fw_port(ui_p)
            item = data.get(f"Port_{fw_p}", {})
            ports.append(
                {
                    "port": ui_p,
                    "edge": item.get(f"Stp_Edge_{fw_p}") == "1",
                    "status": item.get(f"Stp_Status_{fw_p}", ""),
                }
            )
        return {
            "enabled": data.get("stp_enable") == "1",
            "mode": STP_MODE_NAMES.get(str(data.get("stp_mode", "0")), str(data.get("stp_mode", "0"))),
            "mode_raw": str(data.get("stp_mode", "0")),
            "ports": ports,
        }

    def set_stp(
        self,
        *,
        enabled: bool | None = None,
        mode: str | None = None,
        edge: list[int] | None = None,
        no_edge: list[int] | None = None,
    ) -> None:
        current = self.get_stp()
        is_en = current["enabled"] if enabled is None else enabled
        mode_raw = current["mode_raw"] if mode is None else STP_MODES[mode.lower()]
        edge_set = set(edge or [])
        no_edge_set = set(no_edge or [])
        payload: dict[str, str] = {
            "stp_enable": "1" if is_en else "0",
            "stp_mode": mode_raw,
        }
        for row in current["ports"]:
            p = row["port"]
            is_edge = row["edge"]
            if p in edge_set:
                is_edge = True
            if p in no_edge_set:
                is_edge = False
            if is_edge:
                payload[f"psel_cbox{ui_to_fw_port(p)}"] = "on"
        self._post_json("/stp.json", payload)

    # --- Port Mirroring ---

    def get_port_mirror(self) -> dict[str, Any]:
        data = self._get_json("/port_mirror.json")
        mon_fw = int(data.get("MonitoringPortId", 0))
        mon_ui = fw_to_ui_port(mon_fw) if mon_fw in FW_TO_UI_PORT else mon_fw
        port_num = int(data.get("PortNum", 10))
        ports: list[dict[str, Any]] = []
        for ui_p in range(1, port_num + 1):
            fw_p = ui_to_fw_port(ui_p)
            item = data.get(f"Port_{fw_p}", {})
            ports.append(
                {
                    "port": ui_p,
                    "ingress": item.get("Ingress_Status", "Disabled"),
                    "egress": item.get("Egress_Status", "Disabled"),
                }
            )
        return {"monitoring_port": mon_ui, "ports": ports}

    def set_port_mirror(
        self,
        *,
        monitoring_port: int,
        mirrored_ports: list[int],
        ingress: bool,
        egress: bool,
    ) -> None:
        fw_mon = str(ui_to_fw_port(monitoring_port)) if monitoring_port > 0 else "0"
        fw_list = [str(ui_to_fw_port(p)) for p in mirrored_ports if p != monitoring_port]
        self._post_json(
            "/port_mirror.json",
            {
                "Egress_Status": "1" if egress else "0",
                "Ingress_Status": "1" if ingress else "0",
                "mirrored_port_selection": fw_list,
                "mirroring_port_selection": fw_mon,
            },
        )

    # --- Link Aggregation (LAG / LACP) ---

    def get_lag(self) -> dict[str, Any]:
        data = self._get_json("/port_trunk_cfg.json")
        port_num = int(data.get("PortNum", 10))
        ports: list[dict[str, Any]] = []
        for ui_p in range(1, port_num + 1):
            fw_p = ui_to_fw_port(ui_p)
            item = data.get(f"Port_{fw_p}", {})
            mode_val = int(item.get(f"portTypeId_{fw_p}", 0))
            t_val = int(item.get(f"lacpTimeoutId_{fw_p}", 0))
            ports.append(
                {
                    "port": ui_p,
                    "mode": mode_val,
                    "mode_name": LAG_MODE_NAMES.get(mode_val, str(mode_val)),
                    "timeout": t_val,
                    "timeout_name": LACP_TIMEOUT_NAMES.get(t_val, str(t_val)),
                    "group": int(item.get(f"Port_{fw_p}_grpInd", 0)),
                    "link_up": int(item.get(f"Port_{fw_p}_state", 0)) == 1,
                }
            )
        return {"system_priority": int(data.get("system_priority", 32768)), "ports": ports}

    def set_lag(
        self,
        ports: list[int],
        *,
        mode: str,
        group: int = 0,
        timeout: str = "short",
        system_priority: int | None = None,
    ) -> None:
        current = self.get_lag()
        prio = current["system_priority"] if system_priority is None else system_priority
        if prio < 0 or prio > 65535:
            raise ValueError("system_priority must be between 0 and 65535")
        mode_val = LAG_MODES[mode.lower()]
        t_val = LACP_TIMEOUTS[timeout.lower()]
        port_set = set(ports)
        for row in current["ports"]:
            if row["port"] in port_set:
                row["mode"] = mode_val
                row["group"] = group if mode_val > 0 else 0
                row["timeout"] = t_val if mode_val == 2 else 0
        payload = build_lag_payload(prio, current["ports"])
        self._post_json("/port_trunk_cfg.json", payload)

    # --- IGMP Snooping ---

    def get_igmp(self) -> dict[str, Any]:
        cfg = self._get_json("/igmp_config.json")
        entries_raw = self._get_json("/igmp_get_entries.json")
        total = int(entries_raw.get("total_entries", 0))
        entries = [entries_raw[f"Idx_{i}"] for i in range(total) if f"Idx_{i}" in entries_raw]
        return {
            "igmp": cfg.get("igmp") == "on",
            "fast_leave": cfg.get("fast_leave") == "on",
            "snoop_querier": cfg.get("snoop_querier") == "on",
            "entries": entries,
        }

    def set_igmp(
        self,
        *,
        enabled: bool | None = None,
        fast_leave: bool | None = None,
        querier: bool | None = None,
    ) -> None:
        current = self.get_igmp()
        igmp_on = current["igmp"] if enabled is None else enabled
        fl_on = current["fast_leave"] if fast_leave is None else fast_leave
        q_on = current["snoop_querier"] if querier is None else querier
        payload: dict[str, str] = {}
        if igmp_on:
            payload["igmp"] = "on"
        if fl_on:
            payload["fast-leave"] = "on"
        if q_on:
            payload["snoop-querier-sel"] = "on"
        self._post_json("/igmp_config.json", payload)

    # --- Storm Control ---

    def get_storm_control(self) -> dict[str, Any]:
        data = self._get_json("/storm_ctrl_cfg.json")
        return {
            "enabled": data.get("sctrl_state") == "1",
            "rate": int(data.get("sctrl_rate", 0)),
        }

    def set_storm_control(self, *, enabled: bool | None = None, rate: int | None = None) -> None:
        current = self.get_storm_control()
        en = current["enabled"] if enabled is None else enabled
        rt = current["rate"] if rate is None else rate
        self._post_json(
            "/storm_ctrl_cfg.json",
            {"sctrl_state": "1" if en else "0", "sctrl_rate": str(rt)},
        )

    # --- MAC Tables ---

    def get_dynamic_macs(self, *, max_pages: int = 20) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        seen: set[tuple[str, int, int]] = set()
        path = "/mac_get_dynamic_mac_entries.json"
        for _ in range(max_pages):
            data = self._get_json(path)
            total = int(data.get("total_entries", 0))
            if total == 0:
                break
            added = 0
            for idx in range(total):
                item = data.get(f"Idx_{idx}")
                if not item:
                    continue
                mac = str(item.get("Dynamic_mac_addr", "")).upper()
                fw_p = int(item.get("Dynamic_portid", 0))
                ui_p = mac_fw_to_ui_port(fw_p)
                fid = int(item.get("Dynamic_fid", 0))
                age = int(item.get("Dynamic_age_timer", 0))
                key = (mac, ui_p, fid)
                if key not in seen:
                    seen.add(key)
                    rows.append({"mac": mac, "port": ui_p, "fid": fid, "age": age})
                    added += 1
            if total < 50 or added == 0:
                break
            path = "/mac_get_next_dynamic_mac_entries.json"
        return rows

    def clear_dynamic_macs(self) -> None:
        self._post_json("/mac_clear_dynamic_mac_entries.json", {})

    def get_static_macs(self) -> list[dict[str, Any]]:
        data = self._get_json("/mac_get_static_mac_entries.json")
        total = int(data.get("total_entries", 0))
        rows: list[dict[str, Any]] = []
        for idx in range(total):
            item = data.get(f"Idx_{idx}")
            if not item:
                continue
            fw_p = int(item.get("Static_portid", item.get("port_id", 0)))
            rows.append(
                {
                    "mac": str(item.get("Static_mac_addr", item.get("mac_addr", ""))).upper(),
                    "port": mac_fw_to_ui_port(fw_p),
                    "fid": int(item.get("Static_fid", item.get("fid", 0))),
                }
            )
        return rows

    def add_static_mac(self, *, mac: str, port: int, fid: int = 0, save: bool = False) -> None:
        fw_p = str(ui_to_fw_port(port))
        mac_up = mac.upper()
        self._post_json(
            "/mac_add_static_mac_entries.json",
            {"mac-input": mac_up, "port-input": fw_p, "fid-input": str(fid)},
        )
        if save:
            self._post_json(
                "/mac_save_static_mac_entries.json",
                {"mac_txt": mac_up, "port_id_text": fw_p, "fid_text": str(fid)},
            )

    def delete_static_mac(self, *, mac: str, fid: int = 0) -> None:
        self._post_json(
            "/mac_delete_static_mac_entries.json",
            {"mac_addr_txt": mac.upper(), "fid_text": str(fid)},
        )

    def clear_static_macs(self) -> None:
        self._post_json("/mac_clear_static_mac_entries.json", {})

    # --- Config & Firmware ---

    def download_backup(self) -> bytes:
        self._ensure_login()
        raw = self.transport.request("GET", "/config/download")
        if b"login.html" in raw[:200]:
            raise HoracoAuthError("Session expired")
        return raw

    def upload_backup(self, path: Path) -> bytes:
        self._ensure_login()
        body, ctype = build_multipart_body("config_file", path.name, path.read_bytes())
        return self.transport.request("POST", "/config/upload", raw_body=body, content_type=ctype, timeout=30.0)

    def download_firmware(self) -> bytes:
        self._ensure_login()
        raw = self.transport.request("GET", "/firmware/download", timeout=120.0)
        if b"login.html" in raw[:200]:
            raise HoracoAuthError("Session expired")
        return raw

    def upgrade_firmware(self, path: Path) -> str:
        self._ensure_login()
        body, ctype = build_multipart_body("firmware_file", path.name, path.read_bytes())
        raw = self.transport.request("POST", "/firmware/upgrade", raw_body=body, content_type=ctype, timeout=180.0)
        return raw.decode("utf-8", errors="replace")


# --- CLI Formatting & Subcommands ---


def _print_table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    print("  ".join("-" * w for w in widths))
    for row in rows:
        print(fmt.format(*row))


def _out_json(obj: Any) -> int:
    print(json.dumps(obj, indent=2, ensure_ascii=False))
    return 0


def _cmd_status(client: HoracoClient, args: argparse.Namespace) -> int:
    data = client.get_status()
    if args.json:
        return _out_json(data)
    print(f"Model       : {data.get('modle', data.get('des', '?'))}")
    print(f"Description : {data.get('des', '?')}")
    print(f"Firmware    : {data.get('fw_ver', '?')} (hw {data.get('hw_ver', '?')})")
    print(f"IPv4        : {data.get('sys_ipv4', '?')}")
    print(f"IPv6        : {data.get('sys_ipv6', '?')} (LL: {data.get('sys_ipv6_ll', '?')})")
    print(f"MAC         : {data.get('sys_macaddr', '?')}")
    print(f"Temperature : {data.get('temperature', '?')} C")
    return 0


def _cmd_desc(client: HoracoClient, args: argparse.Namespace) -> int:
    client.set_description(args.name)
    print(f"Description updated: {args.name}")
    return 0


def _cmd_ip(client: HoracoClient, args: argparse.Namespace) -> int:
    data = client.get_network_settings()
    if args.json:
        return _out_json(data)
    print(f"IPv4: {data.get('ipAddress')} / {data.get('netmask')}  gw {data.get('gateway')}  (DHCP={'on' if data.get('dhcpEnabled') == '1' else 'off'})")
    print(f"IPv6: {data.get('ipv6Address')}/{data.get('prefixLength')}  gw {data.get('ipv6Gateway')}  (DHCPv6={'on' if data.get('dhcpEnabledIPv6') == '1' else 'off'})")
    return 0


def _cmd_ipv4_set(client: HoracoClient, args: argparse.Namespace) -> int:
    cur = client.get_network_settings()
    ip = args.ip or cur["ipAddress"]
    mask = args.mask or cur["netmask"]
    gw = args.gw or cur["gateway"]
    client.set_ipv4(ip=ip, netmask=mask, gateway=gw, dhcp=args.dhcp)
    print(f"IPv4 applied: {ip} / {mask} gw {gw} (DHCP={'on' if args.dhcp else 'off'})")
    return 0


def _cmd_ipv6_set(client: HoracoClient, args: argparse.Namespace) -> int:
    cur = client.get_network_settings()
    ip = args.ip or cur["ipv6Address"]
    prefix = args.prefix if args.prefix is not None else int(cur.get("prefixLength") or 64)
    gw = args.gw or cur["ipv6Gateway"]
    client.set_ipv6(ip=ip, prefix=prefix, gateway=gw, dhcp=args.dhcp)
    print(f"IPv6 applied: {ip}/{prefix} gw {gw} (DHCPv6={'on' if args.dhcp else 'off'})")
    return 0


def _cmd_passwd(client: HoracoClient, args: argparse.Namespace) -> int:
    user = args.username or client.user
    client.set_password(user, args.new_password)
    print(f"Password updated for user {user}.")
    return 0


def _cmd_ports(client: HoracoClient, args: argparse.Namespace) -> int:
    rows = client.get_ports()
    if args.json:
        return _out_json(rows)
    _print_table(
        ["Port", "Admin", "Link", "Config", "Flow", "RX (err)", "TX (err)"],
        [
            [
                f"{r['port']} ({r['media']})",
                r["admin"],
                r["link"],
                r["speed_cfg"],
                f"{r['flow_cfg']}/{r['flow_actual']}",
                f"{r['rx_good']} ({r['rx_bad']})",
                f"{r['tx_good']} ({r['tx_bad']})",
            ]
            for r in rows
        ],
    )
    return 0


def _cmd_port_set(client: HoracoClient, args: argparse.Namespace) -> int:
    ports = parse_port_spec(args.ports)
    current_ports = {p["port"]: p for p in client.get_ports()}
    ref = current_ports[ports[0]]
    state = STATE_ALIASES[args.state.lower()] if args.state else ("Enable" if ref["admin"] == "Enabled" else "Disable")
    speed = SPEED_ALIASES[args.speed.lower()] if args.speed else ref["speed_cfg"]
    flow = FLOW_ALIASES[args.flow.lower()] if args.flow else ref["flow_cfg"]
    client.set_ports(ports, state=state, speed=speed, flow=flow, save=args.save)
    saved_txt = " and saved to flash" if args.save else " (runtime only, pass --save to persist)"
    print(f"Ports {ports} -> {state}, {speed}, flow={flow}{saved_txt}")
    return 0


def _cmd_stats_clear(client: HoracoClient, _args: argparse.Namespace) -> int:
    client.clear_statistics()
    print("Port counters cleared.")
    return 0


def _cmd_vlan(client: HoracoClient, args: argparse.Namespace) -> int:
    port_vlans = client.get_port_vlans()
    tag_vlans = [v for v in client.get_tag_vlans() if v["enabled"]]
    if args.json:
        return _out_json({"port_vlans": port_vlans, "tag_vlans": tag_vlans})
    print("=== Port VLAN (PVID) ===")
    _print_table(
        ["Port", "Enabled", "PVID", "Untag", "Tag"],
        [
            [str(v["port"]), "yes" if v["enabled"] else "no", str(v["pvid"]), "yes" if v["untag"] else "no", "yes" if v["tag"] else "no"]
            for v in port_vlans
        ],
    )
    print("\n=== Tag VLAN (Active 802.1Q) ===")
    if not tag_vlans:
        print("(no active rules)")
    else:
        _print_table(
            ["BP", "Port", "Type", "Bridge", "Outer VID", "Inner VID"],
            [
                [str(v["bp"]), str(v["port"]), "DblTag" if v["double_tag"] else "SglTag", str(v["bridge"]), str(v["outer_vid"]), str(v["inner_vid"]) if v["double_tag"] else "-"]
                for v in tag_vlans
            ],
        )
    return 0


def _cmd_vlan_port(client: HoracoClient, args: argparse.Namespace) -> int:
    enabled = True if args.enable else (False if args.disable else None)
    untag = None if args.untag is None else args.untag == "on"
    tag = None if args.tag is None else args.tag == "on"
    client.set_port_vlan(args.port, enabled=enabled, pvid=args.pvid, untag=untag, tag=tag, save=args.save)
    saved_txt = " and saved to flash" if args.save else " (runtime only, pass --save to persist)"
    print(f"Port VLAN updated on port {args.port}{saved_txt}")
    return 0


def _cmd_vlan_tag_add(client: HoracoClient, args: argparse.Namespace) -> int:
    slot = client.add_tag_vlan(port=args.port, outer_vid=args.vid, bridge=args.bridge, double_tag=args.double, inner_vid=args.inner_vid, save=args.save)
    saved_txt = " and saved to flash" if args.save else " (runtime only, pass --save to persist)"
    print(f"Tag VLAN added: BP {slot['bp']} port {slot['port']} VID {slot['outer_vid']}{saved_txt}")
    return 0


def _cmd_vlan_tag_del(client: HoracoClient, args: argparse.Namespace) -> int:
    if args.bp is None and (args.port is None or args.vid is None):
        raise ValueError("Specify --bp <index> or both --port <p> and --vid <v>")
    removed = client.delete_tag_vlan(bp=args.bp, port=args.port, vid=args.vid, save=args.save)
    saved_txt = " and saved to flash" if args.save else " (runtime only, pass --save to persist)"
    print(f"Removed {removed} Tag VLAN rule(s){saved_txt}")
    return 0


def _cmd_loop(client: HoracoClient, args: argparse.Namespace) -> int:
    rows = client.get_loop_detection()
    if args.json:
        return _out_json(rows)
    _print_table(
        ["Port", "Protected", "Loop Detected"],
        [[str(r["port"]), "yes" if r["enabled"] else "no", "YES" if r["loop_detected"] else "no"] for r in rows],
    )
    return 0


def _cmd_loop_set(client: HoracoClient, args: argparse.Namespace) -> int:
    en = parse_port_spec(args.enable) if args.enable else None
    dis = parse_port_spec(args.disable) if args.disable else None
    if not en and not dis:
        raise ValueError("Specify --enable <ports> and/or --disable <ports>")
    client.set_loop_detection(enable=en, disable=dis)
    print("Loop detection updated.")
    return 0


def _cmd_stp(client: HoracoClient, args: argparse.Namespace) -> int:
    data = client.get_stp()
    if args.json:
        return _out_json(data)
    print(f"STP: {'enabled' if data['enabled'] else 'disabled'} (mode {data['mode']})")
    _print_table(
        ["Port", "Edge", "State"],
        [[str(r["port"]), "yes" if r["edge"] else "no", r["status"]] for r in data["ports"]],
    )
    return 0


def _cmd_stp_set(client: HoracoClient, args: argparse.Namespace) -> int:
    en = True if args.enable else (False if args.disable else None)
    edge = parse_port_spec(args.edge) if args.edge else None
    no_edge = parse_port_spec(args.no_edge) if args.no_edge else None
    client.set_stp(enabled=en, mode=args.mode, edge=edge, no_edge=no_edge)
    print("STP configuration updated.")
    return 0


def _cmd_mirror(client: HoracoClient, args: argparse.Namespace) -> int:
    data = client.get_port_mirror()
    if args.json:
        return _out_json(data)
    mon = data["monitoring_port"]
    print(f"Monitoring port: {mon if mon > 0 else 'none (disabled)'}")
    _print_table(
        ["Port", "Ingress", "Egress"],
        [[str(r["port"]), r["ingress"], r["egress"]] for r in data["ports"]],
    )
    return 0


def _cmd_mirror_set(client: HoracoClient, args: argparse.Namespace) -> int:
    ports = parse_port_spec(args.ports) if args.ports else []
    client.set_port_mirror(
        monitoring_port=args.monitor,
        mirrored_ports=ports,
        ingress=args.ingress == "on",
        egress=args.egress == "on",
    )
    print(f"Port mirror updated (monitor={args.monitor}, sources={ports}).")
    return 0


def _cmd_lag(client: HoracoClient, args: argparse.Namespace) -> int:
    data = client.get_lag()
    if args.json:
        return _out_json(data)
    print(f"LACP system priority: {data['system_priority']}")
    _print_table(
        ["Port", "Mode", "Group", "Timeout", "Link"],
        [[str(r["port"]), r["mode_name"], str(r["group"]), r["timeout_name"], "Up" if r["link_up"] else "Down"] for r in data["ports"]],
    )
    return 0


def _cmd_lag_set(client: HoracoClient, args: argparse.Namespace) -> int:
    ports = parse_port_spec(args.ports)
    client.set_lag(ports, mode=args.mode, group=args.group, timeout=args.timeout, system_priority=args.sys_prio)
    print(f"Link aggregation updated on ports {ports} (mode={args.mode}, group={args.group}).")
    return 0


def _cmd_igmp(client: HoracoClient, args: argparse.Namespace) -> int:
    data = client.get_igmp()
    if args.json:
        return _out_json(data)
    print(f"IGMP snooping : {'enabled' if data['igmp'] else 'disabled'}")
    print(f"Fast leave    : {'enabled' if data['fast_leave'] else 'disabled'}")
    print(f"Querier       : {'enabled' if data['snoop_querier'] else 'disabled'}")
    print(f"Entries       : {len(data['entries'])}")
    return 0


def _cmd_igmp_set(client: HoracoClient, args: argparse.Namespace) -> int:
    en = True if args.enable else (False if args.disable else None)
    fl = None if args.fast_leave is None else args.fast_leave == "on"
    q = None if args.querier is None else args.querier == "on"
    client.set_igmp(enabled=en, fast_leave=fl, querier=q)
    print("IGMP configuration updated.")
    return 0


def _cmd_storm(client: HoracoClient, args: argparse.Namespace) -> int:
    data = client.get_storm_control()
    if args.json:
        return _out_json(data)
    print(f"Storm control: {'enabled' if data['enabled'] else 'disabled'} (rate: {data['rate']})")
    return 0


def _cmd_storm_set(client: HoracoClient, args: argparse.Namespace) -> int:
    en = True if args.enable else (False if args.disable else None)
    client.set_storm_control(enabled=en, rate=args.rate)
    print("Storm control updated.")
    return 0


def _cmd_mac(client: HoracoClient, args: argparse.Namespace) -> int:
    macs = client.get_dynamic_macs()
    if args.port is not None:
        macs = [m for m in macs if m["port"] == args.port]
    if args.search:
        needle = args.search.upper()
        macs = [m for m in macs if needle in m["mac"]]
    macs.sort(key=lambda m: (m["port"], m["mac"]))
    if args.json:
        return _out_json(macs)
    if not macs:
        print("(no MAC entries found)")
        return 0
    _print_table(
        ["Port", "MAC", "FID", "Age (s)"],
        [[str(m["port"]), m["mac"], str(m["fid"]), str(m["age"])] for m in macs],
    )
    print(f"\nTotal: {len(macs)} entry(ies)")
    return 0


def _cmd_mac_clear(client: HoracoClient, _args: argparse.Namespace) -> int:
    client.clear_dynamic_macs()
    print("Dynamic MAC table cleared.")
    return 0


def _cmd_mac_static(client: HoracoClient, args: argparse.Namespace) -> int:
    macs = client.get_static_macs()
    if args.json:
        return _out_json(macs)
    if not macs:
        print("(no static MAC entries)")
        return 0
    _print_table(["Port", "MAC", "FID"], [[str(m["port"]), m["mac"], str(m["fid"])] for m in macs])
    return 0


def _cmd_mac_static_add(client: HoracoClient, args: argparse.Namespace) -> int:
    client.add_static_mac(mac=args.mac, port=args.port, fid=args.fid, save=args.save)
    saved_txt = " and saved to flash" if args.save else " (runtime only, pass --save to persist)"
    print(f"Static MAC added: {args.mac.upper()} on port {args.port} (FID {args.fid}){saved_txt}")
    return 0


def _cmd_mac_static_del(client: HoracoClient, args: argparse.Namespace) -> int:
    client.delete_static_mac(mac=args.mac, fid=args.fid)
    print(f"Static MAC removed: {args.mac.upper()} (FID {args.fid})")
    return 0


def _cmd_mac_static_clear(client: HoracoClient, args: argparse.Namespace) -> int:
    if not args.yes:
        print("Pass --yes to clear all static MAC entries.", file=sys.stderr)
        return 2
    client.clear_static_macs()
    print("Static MAC table cleared.")
    return 0


def _cmd_backup(client: HoracoClient, args: argparse.Namespace) -> int:
    raw = client.download_backup()
    if args.output:
        dest = Path(args.output).expanduser()
    else:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = Path(f"horaco-config-{stamp}.cfg")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw)
    print(f"Backup written: {dest} ({len(raw)} bytes)")
    return 0


def _cmd_restore(client: HoracoClient, args: argparse.Namespace) -> int:
    if not args.yes:
        print("Pass --yes to upload this configuration to the switch.", file=sys.stderr)
        return 2
    src = Path(args.file).expanduser()
    if not src.is_file():
        raise ValueError(f"File not found: {src}")
    client.upload_backup(src)
    print("Configuration uploaded. Reboot the switch (`horaco reboot --yes`) to apply.")
    return 0


def _cmd_fw_download(client: HoracoClient, args: argparse.Namespace) -> int:
    raw = client.download_firmware()
    if args.output:
        dest = Path(args.output).expanduser()
    else:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = Path(f"horaco-firmware-{stamp}.bin")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw)
    print(f"Firmware saved: {dest} ({len(raw)} bytes)")
    return 0


def _cmd_fw_upgrade(client: HoracoClient, args: argparse.Namespace) -> int:
    if not args.yes:
        print("Pass --yes to flash this firmware onto the switch.", file=sys.stderr)
        return 2
    src = Path(args.file).expanduser()
    if not src.is_file():
        raise ValueError(f"File not found: {src}")
    resp = client.upgrade_firmware(src)
    print(f"Switch response: {resp.strip()}")
    return 0


def _cmd_reboot(client: HoracoClient, args: argparse.Namespace) -> int:
    if not args.yes:
        print("Pass --yes to confirm switch reboot.", file=sys.stderr)
        return 2
    client.reboot()
    print("Reboot command sent to switch.")
    return 0


def _cmd_factory_reset(client: HoracoClient, args: argparse.Namespace) -> int:
    if not args.yes:
        print("Pass --yes to confirm factory reset.", file=sys.stderr)
        return 2
    client.factory_reset()
    print("Factory reset command sent to switch.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="horaco",
        description="CLI for Horaco / GoodTop ZX310S-8T2XS (MaxLinear MxL86282S) managed switches.",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("HORACO_HOST", DEFAULT_HOST),
        help=f"Switch IP or URL (env: HORACO_HOST, default: {DEFAULT_HOST})",
    )
    parser.add_argument(
        "--user",
        default=os.environ.get("HORACO_USER", DEFAULT_USER),
        help=f"Username (env: HORACO_USER, default: {DEFAULT_USER})",
    )
    parser.add_argument(
        "--password",
        default=os.environ.get("HORACO_PASSWORD", DEFAULT_PASSWORD),
        help="Password (env: HORACO_PASSWORD, default: admin)",
    )
    parser.add_argument("--json", action="store_true", help="Output raw/structured JSON")

    sub = parser.add_subparsers(dest="command", required=True)

    # System
    sub.add_parser("status", help="System info, IP, MAC, and temperature").set_defaults(func=_cmd_status)
    p = sub.add_parser("desc", help="Set switch description (1..16 chars)")
    p.add_argument("name")
    p.set_defaults(func=_cmd_desc)

    sub.add_parser("ip", help="Show IPv4 and IPv6 settings").set_defaults(func=_cmd_ip)
    p = sub.add_parser("ipv4-set", help="Configure switch IPv4")
    p.add_argument("--ip")
    p.add_argument("--mask")
    p.add_argument("--gw")
    p.add_argument("--dhcp", action="store_true")
    p.set_defaults(func=_cmd_ipv4_set)

    p = sub.add_parser("ipv6-set", help="Configure switch IPv6")
    p.add_argument("--ip")
    p.add_argument("--prefix", type=int)
    p.add_argument("--gw")
    p.add_argument("--dhcp", action="store_true")
    p.set_defaults(func=_cmd_ipv6_set)

    p = sub.add_parser("passwd", help="Change admin password")
    p.add_argument("new_password")
    p.add_argument("--username", help="Username (default: --user)")
    p.set_defaults(func=_cmd_passwd)

    # Ports & stats
    sub.add_parser("ports", help="Status, link speed, and counters for all 10 ports").set_defaults(func=_cmd_ports)
    p = sub.add_parser("port-set", help="Configure one or more ports")
    p.add_argument("ports", help="Front-panel ports (e.g. 1, 1,5,9, or 1-4)")
    p.add_argument("--state", choices=sorted(STATE_ALIASES))
    p.add_argument("--speed", choices=sorted(SPEED_ALIASES))
    p.add_argument("--flow", choices=sorted(FLOW_ALIASES))
    p.add_argument("--save", action="store_true", help="Persist to flash")
    p.set_defaults(func=_cmd_port_set)
    sub.add_parser("stats-clear", help="Reset port packet counters").set_defaults(func=_cmd_stats_clear)

    # VLANs
    sub.add_parser("vlan", help="Show Port VLANs (PVID) and active Tag VLANs").set_defaults(func=_cmd_vlan)
    p = sub.add_parser("vlan-port", help="Configure Port VLAN (PVID) on a port")
    p.add_argument("port", type=int, choices=range(1, 11))
    g = p.add_mutually_exclusive_group()
    g.add_argument("--enable", action="store_true")
    g.add_argument("--disable", action="store_true")
    p.add_argument("--pvid", type=int)
    p.add_argument("--untag", choices=["on", "off"])
    p.add_argument("--tag", choices=["on", "off"])
    p.add_argument("--save", action="store_true", help="Persist to flash")
    p.set_defaults(func=_cmd_vlan_port)

    p = sub.add_parser("vlan-tag-add", help="Add an 802.1Q Tag VLAN rule")
    p.add_argument("--port", type=int, choices=range(1, 11), required=True)
    p.add_argument("--vid", type=int, required=True)
    p.add_argument("--bridge", type=int)
    p.add_argument("--double", action="store_true", help="Enable QinQ (DblTag)")
    p.add_argument("--inner-vid", type=int, default=0)
    p.add_argument("--save", action="store_true", help="Persist to flash")
    p.set_defaults(func=_cmd_vlan_tag_add)

    p = sub.add_parser("vlan-tag-del", help="Delete a Tag VLAN rule")
    p.add_argument("--bp", type=int)
    p.add_argument("--port", type=int, choices=range(1, 11))
    p.add_argument("--vid", type=int)
    p.add_argument("--save", action="store_true", help="Persist to flash")
    p.set_defaults(func=_cmd_vlan_tag_del)

    # L2 features
    sub.add_parser("loop", help="Show loop detection status").set_defaults(func=_cmd_loop)
    p = sub.add_parser("loop-set", help="Enable/disable loop detection per port")
    p.add_argument("--enable", help="Ports to protect (e.g. 1-8)")
    p.add_argument("--disable", help="Ports to unprotect")
    p.set_defaults(func=_cmd_loop_set)

    sub.add_parser("stp", help="Show STP/RSTP status").set_defaults(func=_cmd_stp)
    p = sub.add_parser("stp-set", help="Configure STP/RSTP")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--enable", action="store_true")
    g.add_argument("--disable", action="store_true")
    p.add_argument("--mode", choices=["stp", "rstp"])
    p.add_argument("--edge", help="Ports to mark as Edge")
    p.add_argument("--no-edge", help="Ports to unmark as Edge")
    p.set_defaults(func=_cmd_stp_set)

    sub.add_parser("mirror", help="Show port mirroring status").set_defaults(func=_cmd_mirror)
    p = sub.add_parser("mirror-set", help="Configure port mirroring")
    p.add_argument("--monitor", type=int, choices=range(0, 11), required=True, help="Monitoring port (0 to disable)")
    p.add_argument("--ports", help="Source ports to mirror (e.g. 1,5)")
    p.add_argument("--ingress", choices=["on", "off"], default="off")
    p.add_argument("--egress", choices=["on", "off"], default="off")
    p.set_defaults(func=_cmd_mirror_set)

    sub.add_parser("lag", help="Show link aggregation (LAG/LACP) status").set_defaults(func=_cmd_lag)
    p = sub.add_parser("lag-set", help="Configure LAG/LACP on ports")
    p.add_argument("ports", help="Front-panel ports (e.g. 9,10)")
    p.add_argument("--mode", choices=["static", "lag", "lacp"], required=True)
    p.add_argument("--group", type=int, default=0)
    p.add_argument("--timeout", choices=["short", "long"], default="short")
    p.add_argument("--sys-prio", type=int, help="LACP system priority (0..65535)")
    p.set_defaults(func=_cmd_lag_set)

    sub.add_parser("igmp", help="Show IGMP snooping status").set_defaults(func=_cmd_igmp)
    p = sub.add_parser("igmp-set", help="Configure IGMP snooping")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--enable", action="store_true")
    g.add_argument("--disable", action="store_true")
    p.add_argument("--fast-leave", choices=["on", "off"])
    p.add_argument("--querier", choices=["on", "off"])
    p.set_defaults(func=_cmd_igmp_set)

    sub.add_parser("storm", help="Show storm control status").set_defaults(func=_cmd_storm)
    p = sub.add_parser("storm-set", help="Configure storm control")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--enable", action="store_true")
    g.add_argument("--disable", action="store_true")
    p.add_argument("--rate", type=int)
    p.set_defaults(func=_cmd_storm_set)

    # MAC tables
    p = sub.add_parser("mac", help="Show dynamic MAC table")
    p.add_argument("--port", type=int, choices=range(1, 11))
    p.add_argument("--search")
    p.set_defaults(func=_cmd_mac)
    sub.add_parser("mac-clear", help="Clear dynamic MAC table").set_defaults(func=_cmd_mac_clear)

    sub.add_parser("mac-static", help="List static MAC entries").set_defaults(func=_cmd_mac_static)
    p = sub.add_parser("mac-static-add", help="Add a static MAC entry")
    p.add_argument("--mac", required=True)
    p.add_argument("--port", type=int, choices=range(1, 11), required=True)
    p.add_argument("--fid", type=int, default=0)
    p.add_argument("--save", action="store_true")
    p.set_defaults(func=_cmd_mac_static_add)

    p = sub.add_parser("mac-static-del", help="Delete a static MAC entry")
    p.add_argument("--mac", required=True)
    p.add_argument("--fid", type=int, default=0)
    p.set_defaults(func=_cmd_mac_static_del)

    p = sub.add_parser("mac-static-clear", help="Clear all static MAC entries (requires --yes)")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=_cmd_mac_static_clear)

    # Backup, firmware, reboot
    p = sub.add_parser("backup", help="Download binary switch configuration")
    p.add_argument("output", nargs="?")
    p.set_defaults(func=_cmd_backup)

    p = sub.add_parser("restore", help="Upload binary configuration (requires --yes)")
    p.add_argument("file")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=_cmd_restore)

    p = sub.add_parser("fw-download", help="Download current firmware image")
    p.add_argument("output", nargs="?")
    p.set_defaults(func=_cmd_fw_download)

    p = sub.add_parser("fw-upgrade", help="Flash a firmware image (requires --yes)")
    p.add_argument("file")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=_cmd_fw_upgrade)

    p = sub.add_parser("reboot", help="Reboot the switch (requires --yes)")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=_cmd_reboot)

    p = sub.add_parser("factory-reset", help="Factory reset the switch (requires --yes)")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=_cmd_factory_reset)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    client = HoracoClient(host=args.host, user=args.user, password=args.password)
    try:
        return args.func(client, args)
    except (HoracoError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
