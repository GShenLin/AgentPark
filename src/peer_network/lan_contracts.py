from ipaddress import ip_address, ip_network

from pydantic import Field, field_validator

from .contracts import Contract, DeviceName, Signal


LAN_IDENTITY_PATH = "/api/peers/lan/identity"
LAN_OFFER_PATH = "/api/peers/lan/offer"
LAN_SIGNAL_BODY_LIMIT = 128 * 1024
LAN_PROTOCOL = "agentpark.lan.v1"
LAN_RANGES = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))


def lan_ip(value: str) -> str:
    value = value.strip()
    if "%" in value:
        raise ValueError("局域网地址不支持 IPv6 作用域标识。")
    address = ip_address(value)
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if not any(address in network for network in LAN_RANGES):
        raise ValueError("请输入私有 IPv4 或 ULA IPv6 地址。")
    return str(address)


class LanAddress(Contract):
    ip: str = Field(max_length=64)
    port: int = Field(ge=1, le=65535)

    _validate_ip = field_validator("ip")(lan_ip)

    @property
    def endpoint(self) -> str:
        host = f"[{self.ip}]" if ":" in self.ip else self.ip
        return f"{host}:{self.port}"


class LanDevice(LanAddress):
    peer_id: str = Field(pattern=r"^[0-9a-f]{64}$")


class LanChallenge(Contract):
    nonce: str = Field(pattern=r"^[0-9a-f]{32}$")


class LanIdentity(LanChallenge):
    name: DeviceName
    public_key: str = Field(min_length=40, max_length=60)
    signature: str = Field(min_length=80, max_length=100)


class LanSignal(Signal):
    expires_at: int = Field(ge=0, le=2**53 - 1)
