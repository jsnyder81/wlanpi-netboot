import ipaddress

import pytest
import settings

HERE = ipaddress.IPv4Interface("192.168.50.1/24")


def config(monkeypatch, **env):
    values = {"DHCP_POOL": "192.168.50.100-192.168.50.199", "DHCP_ROUTER": "", "DHCP_DNS": "", "DHCP_LEASE_SECONDS": "", **env}
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return settings.kea_config("eth0", HERE)["Dhcp4"]["subnet4"][0]


def test_option_66_points_here(monkeypatch):
    subnet = config(monkeypatch, DHCP_ROUTER="192.168.50.254", DHCP_DNS="1.1.1.1, 8.8.8.8")
    options = {o["name"]: o["data"] for o in subnet["option-data"]}
    assert options == {"tftp-server-name": "192.168.50.1", "routers": "192.168.50.254", "domain-name-servers": "1.1.1.1, 8.8.8.8"}
    assert subnet["subnet"] == "192.168.50.0/24"


def test_no_router_option_when_empty(monkeypatch):
    assert [o["name"] for o in config(monkeypatch)["option-data"]] == ["tftp-server-name"]


@pytest.mark.parametrize(
    "env",
    [
        {"DHCP_POOL": ""},
        {"DHCP_POOL": "192.168.50.100"},
        {"DHCP_POOL": "192.168.50.20-192.168.50.10"},
        {"DHCP_POOL": "192.168.51.10-192.168.51.20"},
        {"DHCP_POOL": "192.168.50.1-192.168.50.20"},
        {"DHCP_ROUTER": "192.168.50.150"},
        {"DHCP_ROUTER": "10.0.0.1"},
        {"DHCP_DNS": "dns.example.com"},
        {"DHCP_LEASE_SECONDS": "soon"},
    ],
)
def test_bad_settings_name_the_problem(monkeypatch, env):
    with pytest.raises(settings.SettingsError, match=next(iter(env))[:5]):
        config(monkeypatch, **env)


def test_server_ip_must_be_on_this_machine(monkeypatch):
    monkeypatch.setattr(settings, "_ip_json", lambda *a: [{"ifname": "eth0", "addr_info": [{"local": "192.168.50.1", "prefixlen": 24}]}])
    monkeypatch.setenv("SERVER_IP", "192.168.50.1")
    assert settings.check_server() == ("eth0", HERE)
    monkeypatch.setenv("SERVER_IP", "192.168.50.2")
    with pytest.raises(settings.SettingsError, match=r"192\.168\.50\.1 \(eth0\)"):
        settings.check_server()
