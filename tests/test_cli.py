"""Unit tests for horaco-cli."""

from __future__ import annotations

import json
from typing import Any

import pytest

from horaco_cli import cli as horaco


class FakeTransport:
    """Mock HTTP transport for unit tests without a live switch."""

    def __init__(self, responses: dict[tuple[str, str], Any]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, Any]] = []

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
        self.calls.append((method, path, payload if raw_body is None else raw_body))
        key = (method, path)
        if key not in self.responses:
            raise AssertionError(f"Unexpected request: {method} {path}")
        val = self.responses[key]
        if callable(val):
            val = val(payload)
        if isinstance(val, bytes):
            return val
        if isinstance(val, str):
            return val.encode("utf-8")
        return json.dumps(val).encode("utf-8")


def test_port_mapping_swaps_9_and_10() -> None:
    for p in range(1, 9):
        assert horaco.ui_to_fw_port(p) == p
        assert horaco.fw_to_ui_port(p) == p
    assert horaco.ui_to_fw_port(9) == 10
    assert horaco.ui_to_fw_port(10) == 9
    assert horaco.fw_to_ui_port(10) == 9
    assert horaco.fw_to_ui_port(9) == 10


def test_dynamic_mac_port_mapping() -> None:
    assert horaco.mac_fw_to_ui_port(1) == 1
    assert horaco.mac_fw_to_ui_port(8) == 8
    assert horaco.mac_fw_to_ui_port(9) == 10
    assert horaco.mac_fw_to_ui_port(13) == 9


def test_parse_port_spec() -> None:
    assert horaco.parse_port_spec("1") == [1]
    assert horaco.parse_port_spec("1,3,9") == [1, 3, 9]
    assert horaco.parse_port_spec("2-4,10") == [2, 3, 4, 10]
    with pytest.raises(ValueError):
        horaco.parse_port_spec("0")
    with pytest.raises(ValueError):
        horaco.parse_port_spec("11")


def test_login_uses_md5_credentials() -> None:
    md5_admin = "21232f297a57a5a743894a0e4a801fc3"
    transport = FakeTransport(
        {
            ("GET", f"/authorize?loginusr={md5_admin}&loginpwd={md5_admin}"): "http://192.0.2.10:80/setup.html",
            ("GET", "/status.json"): {
                "modle": "ZX310S-8T2XS",
                "fw_ver": "1.0.0.6",
                "hw_ver": "A0",
                "sys_ipv4": "192.0.2.10",
                "sys_macaddr": "00:11:22:33:44:55",
                "temperature": "55",
                "des": "ZX310S-8T2XS",
            },
        }
    )
    client = horaco.HoracoClient("192.0.2.10", "admin", "admin", transport=transport)
    status = client.get_status()
    assert status["modle"] == "ZX310S-8T2XS"
    assert status["fw_ver"] == "1.0.0.6"
    assert transport.calls[0][1] == f"/authorize?loginusr={md5_admin}&loginpwd={md5_admin}"


def test_login_failure_raises() -> None:
    md5_bad = "acbd18db4cc2f85cedef654fccc4a4d8"
    transport = FakeTransport(
        {
            ("GET", f"/authorize?loginusr={md5_bad}&loginpwd={md5_bad}"): "<script>window.location.href = 'http://192.0.2.10:80/login.html';</script>",
        }
    )
    client = horaco.HoracoClient("192.0.2.10", "foo", "foo", transport=transport)
    with pytest.raises(horaco.HoracoAuthError):
        client.login()


def test_get_ports_merges_settings_and_stats_with_sfp_swap() -> None:
    settings: dict[str, Any] = {"PortNum": "10"}
    stats: dict[str, Any] = {"PortNum": "10"}
    for i in range(1, 11):
        settings[f"Port_{i}"] = {
            "Port_Id": str(i),
            "Port_Status": "Enabled",
            "Spd_Duplex_Cfg": "Auto",
            "Spd_Duplex_Actual": "10GbpsFull" if i == 10 else "Link Down",
            "Flow_Ctrl_Cfg": "On",
            "Flow_Ctrl_Actual": "Off",
        }
        stats[f"Port_{i}"] = {
            "Port_Id": str(i),
            "Port_Status": "Enabled",
            "Link_Status": "10GbpsFull" if i == 10 else "Link Down",
            "TxGoodPkt": str(i * 100),
            "TxBadPkt": "0",
            "RxGoodPkt": str(i * 200),
            "RxBadPkt": "0",
        }
    transport = FakeTransport(
        {
            ("GET", "/port_setting_load.json"): settings,
            ("GET", "/port_statistics.json"): stats,
        }
    )
    client = horaco.HoracoClient("192.0.2.10", "admin", "admin", transport=transport)
    client._logged_in = True
    ports = client.get_ports()
    assert len(ports) == 10
    p9 = next(p for p in ports if p["port"] == 9)
    p10 = next(p for p in ports if p["port"] == 10)
    assert p9["link"] == "10GbpsFull"
    assert p9["tx_good"] == 1000
    assert p10["link"] == "Link Down"
    assert p10["tx_good"] == 900


def test_set_ports_maps_ui_to_fw_and_saves() -> None:
    transport = FakeTransport(
        {
            ("POST", "/apply_user_port_setting.json"): "",
            ("POST", "/save_user_port_setting.json"): "",
        }
    )
    client = horaco.HoracoClient("192.0.2.10", "admin", "admin", transport=transport)
    client._logged_in = True
    client.set_ports([1, 9], state="Enable", speed="2500Mbps Full", flow="On", save=True)
    assert transport.calls[0] == (
        "POST",
        "/apply_user_port_setting.json",
        {
            "port_sts": "Enable",
            "port_spd_duplex": "2500Mbps Full",
            "flow_ctrl": "On",
            "port_num": 2,
            "port_list": ["1", "10"],
        },
    )
    assert transport.calls[1] == ("POST", "/save_user_port_setting.json", {})


def test_build_port_vlan_payload() -> None:
    entries = [
        {"port": i, "enabled": False, "pvid": 0, "untag": False, "tag": False}
        for i in range(1, 11)
    ]
    entries[8] = {"port": 9, "enabled": True, "pvid": 70, "untag": True, "tag": False}
    payload = horaco.build_port_vlan_payload(entries)
    assert payload == {
        "checkbox_10": "on",
        "fidName_10": "70",
        "checkboxUntag_10": "on",
    }


def test_build_tag_vlan_payload() -> None:
    entries = [
        {"bp": 0, "enabled": True, "double_tag": False, "port": 9, "bridge": 70, "outer_vid": 70, "inner_vid": 0},
        {"bp": 1, "enabled": False, "double_tag": False, "port": 1, "bridge": 0, "outer_vid": 0, "inner_vid": 0},
        {"bp": 2, "enabled": True, "double_tag": True, "port": 2, "bridge": 20, "outer_vid": 20, "inner_vid": 100},
    ]
    payload = horaco.build_tag_vlan_payload(entries)
    assert payload == {
        "bpCboxName_0": "on",
        "vtypeName_0": "0",
        "ppName_0": "10",
        "brName_0": "70",
        "oVidName_0": "70",
        "bpCboxName_2": "on",
        "vtypeName_2": "1",
        "ppName_2": "2",
        "brName_2": "20",
        "oVidName_2": "20",
        "iVidName_2": "100",
    }


def test_get_dynamic_macs_paginates_and_maps_ports() -> None:
    page1 = {
        "Idx_0": {"Dynamic_idx": "1", "Dynamic_mac_addr": "00:11:22:33:44:01", "Dynamic_fid": "0", "Dynamic_portid": "13", "Dynamic_age_timer": "300"},
        "total_entries": "50",
    }
    page2 = {
        "Idx_0": {"Dynamic_idx": "51", "Dynamic_mac_addr": "00:11:22:33:44:02", "Dynamic_fid": "70", "Dynamic_portid": "9", "Dynamic_age_timer": "250"},
        "total_entries": "1",
    }
    transport = FakeTransport(
        {
            ("GET", "/mac_get_dynamic_mac_entries.json"): page1,
            ("GET", "/mac_get_next_dynamic_mac_entries.json"): page2,
        }
    )
    client = horaco.HoracoClient("192.0.2.10", "admin", "admin", transport=transport)
    client._logged_in = True
    macs = client.get_dynamic_macs()
    assert macs == [
        {"mac": "00:11:22:33:44:01", "port": 9, "fid": 0, "age": 300},
        {"mac": "00:11:22:33:44:02", "port": 10, "fid": 70, "age": 250},
    ]


def test_set_ipv4_and_passwd_and_desc() -> None:
    md5_u = "21232f297a57a5a743894a0e4a801fc3"
    md5_p = "4a7d1ed414474e4033ac29ccb8653d9b"
    transport = FakeTransport(
        {
            ("POST", "/network_settings_ipv4.json"): {"alert_msg": "Success"},
            ("POST", "/user_ac_cfg.json"): "",
            ("POST", "/set_des.json"): "",
        }
    )
    client = horaco.HoracoClient("192.0.2.10", "admin", "admin", transport=transport)
    client._logged_in = True
    client.set_ipv4(ip="192.0.2.10", netmask="255.255.255.0", gateway="192.0.2.1", dhcp=False)
    client.set_password("admin", "0000")
    client.set_description("SWITCH-LAB")
    assert transport.calls[0][2] == {
        "input_ip": "192.0.2.10",
        "input_netmask": "255.255.255.0",
        "input_gateway": "192.0.2.1",
        "dhcp_enable": "0",
    }
    assert transport.calls[1][2] == {"usr": md5_u, "new_pwd": md5_p}
    assert transport.calls[2][2] == {"input_des": "SWITCH-LAB"}


def test_set_stp_loop_mirror_lag_igmp_storm() -> None:
    stp_get = {
        "stp_enable": "0",
        "stp_mode": "0",
        "num_ports": "10",
        **{f"Port_{i}": {f"Stp_Edge_{i}": "0", f"Stp_Status_{i}": "Forward"} for i in range(1, 11)},
    }
    loop_get = {
        "PortNum": "10",
        **{f"Port_{i}": {f"Locken_{i}": "0", f"Violdetd_{i}": "0"} for i in range(1, 11)},
    }
    loop_status = {"PortNum": "10", **{f"Violdetd_{i}": "0" for i in range(1, 11)}}
    lag_get = {
        "PortNum": 10,
        "system_priority": 32768,
        **{
            f"Port_{i}": {
                f"portTypeId_{i}": 0,
                f"lacpTimeoutId_{i}": 0,
                f"Port_{i}_grpInd": 0,
                f"Port_{i}_state": 0,
            }
            for i in range(1, 11)
        },
    }
    transport = FakeTransport(
        {
            ("GET", "/stp.json"): stp_get,
            ("POST", "/stp.json"): "",
            ("GET", "/port_lock_cfg.json"): loop_get,
            ("GET", "/port_loop_status.json"): loop_status,
            ("POST", "/port_lock_cfg.json"): "",
            ("POST", "/port_mirror.json"): "",
            ("GET", "/port_trunk_cfg.json"): lag_get,
            ("POST", "/port_trunk_cfg.json"): "",
            ("GET", "/igmp_config.json"): {"igmp": "off", "fast_leave": "on", "snoop_querier": "off"},
            ("GET", "/igmp_get_entries.json"): {"total_entries": "0"},
            ("POST", "/igmp_config.json"): "",
            ("GET", "/storm_ctrl_cfg.json"): {"sctrl_rate": "100", "sctrl_state": "0"},
            ("POST", "/storm_ctrl_cfg.json"): "",
        }
    )
    client = horaco.HoracoClient("192.0.2.10", "admin", "admin", transport=transport)
    client._logged_in = True

    client.set_stp(enabled=True, mode="rstp", edge=[1, 9])
    assert transport.calls[1] == ("POST", "/stp.json", {"stp_enable": "1", "stp_mode": "1", "psel_cbox1": "on", "psel_cbox10": "on"})

    client.set_loop_detection(enable=[9])
    assert transport.calls[4] == ("POST", "/port_lock_cfg.json", {"psel_cbox10": "on"})

    client.set_port_mirror(monitoring_port=9, mirrored_ports=[1, 10], ingress=True, egress=False)
    assert transport.calls[5] == (
        "POST",
        "/port_mirror.json",
        {
            "Egress_Status": "0",
            "Ingress_Status": "1",
            "mirrored_port_selection": ["1", "9"],
            "mirroring_port_selection": "10",
        },
    )

    client.set_lag([9, 10], mode="lacp", group=1, timeout="long", system_priority=4096)
    lag_post = transport.calls[7][2]
    assert lag_post["system_priority"] == "4096"
    assert lag_post["portTypeId_10"] == "2"
    assert lag_post["lacpTimeoutId_10"] == "1"
    assert lag_post["Port_10_grpInd"] == "1"
    assert lag_post["portTypeId_9"] == "2"

    client.set_igmp(enabled=True, querier=True)
    assert transport.calls[10] == ("POST", "/igmp_config.json", {"igmp": "on", "fast-leave": "on", "snoop-querier-sel": "on"})

    client.set_storm_control(enabled=True, rate=50)
    assert transport.calls[12] == ("POST", "/storm_ctrl_cfg.json", {"sctrl_state": "1", "sctrl_rate": "50"})


def test_build_multipart_body() -> None:
    body, ctype = horaco.build_multipart_body("config_file", "test.cfg", b"BIN123")
    assert ctype.startswith("multipart/form-data; boundary=")
    assert b'name="config_file"; filename="test.cfg"' in body
    assert b"BIN123" in body
