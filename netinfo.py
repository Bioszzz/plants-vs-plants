# -*- coding: utf-8 -*-
"""本机联机地址候选枚举（只用标准库）。

房主控制台要告诉朋友连哪个 IP。旧版 lan_ip() 只看默认出口路由，手机连着
需要认证的校园 Wi-Fi、同时开着流量时会报出蜂窝的 10.x —— 真正能连的是
wlan0 上的 172.x。这里改用「枚举全部非回环 IPv4 地址 + 标出来源」，让控制台
自己挑（默认 Wi-Fi/以太网优先，虚拟网卡单独标出来）。

返回项格式：
    {"ip": "172.20.10.3", "iface": "wlan0", "desc": "WLAN",
     "kind": "wifi", "label": "Wi-Fi", "virtual": False}

kind: wifi / lan / cell / vpn / hotspot / virtual / other
"""
import ipaddress
import os
import re
import socket
import sys


def _is_usable(ip):
    try:
        a = ipaddress.IPv4Address(ip)
    except ValueError:
        return False
    return not (a.is_loopback or a.is_link_local or a.is_unspecified
                or a.is_multicast)


def _kind_label(kind, iface="", desc=""):
    text = ("%s %s" % (iface or "", desc or "")).lower()
    # 虚拟网卡先判：vEthernet 名字里也带 ethernet，不先拦会当成本地以太网
    if any(k in text for k in (
            "vethernet", "hyper-v", "wsl", "docker", "vmware", "vmnet",
            "virtualbox", "vbox", "loopback", "npcap", "bluetooth",
            "蓝牙", "虚拟")):
        return "virtual", "虚拟网卡"
    if any(k in text for k in ("wlan", "wi-fi", "wifi", "wireless", "无线")):
        return "wifi", "Wi-Fi"
    if any(k in text for k in ("wi-fi direct", "local area connection*",
                               "本地连接*", "mobile hotspot", "热点")):
        return "hotspot", "热点"
    if any(k in text for k in ("rmnet", "ccmni", "wwan", "cellular",
                               "蜂窝", "移动网络")):
        return "cell", "蜂窝"
    if any(k in text for k in ("tailscale", "wireguard", "wintun",
                               "openvpn", "tap-windows", "zerotier",
                               "radmin", "tun", "tap", "ppp", "vpn")):
        return "vpn", "VPN"
    if any(k in text for k in ("以太网", "ethernet", "gigabit", "eth")):
        return "lan", "以太网"
    return None, None


def _windows_adapters():
    """Windows: GetAdaptersAddresses（ctypes，无需第三方库）。"""
    import ctypes
    from ctypes import wintypes

    class SOCKET_ADDRESS(ctypes.Structure):
        _fields_ = [("lpSockaddr", ctypes.c_void_p),
                    ("iSockaddrLength", ctypes.c_int)]

    class IP_ADAPTER_UNICAST_ADDRESS(ctypes.Structure):
        pass

    IP_ADAPTER_UNICAST_ADDRESS._fields_ = [
        ("Length", wintypes.ULONG),
        ("Flags", wintypes.DWORD),
        ("Next", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS)),
        ("Address", SOCKET_ADDRESS),
        ("PrefixOrigin", ctypes.c_int),
        ("SuffixOrigin", ctypes.c_int),
        ("DadState", ctypes.c_int),
        ("ValidLifetime", wintypes.ULONG),
        ("PreferredLifetime", wintypes.ULONG),
        ("LeaseLifetime", wintypes.ULONG),
        ("OnLinkPrefixLength", ctypes.c_ubyte),
    ]

    class IP_ADAPTER_ADDRESSES(ctypes.Structure):
        pass

    IP_ADAPTER_ADDRESSES._fields_ = [
        ("Length", wintypes.ULONG),
        ("IfIndex", wintypes.DWORD),
        ("Next", ctypes.POINTER(IP_ADAPTER_ADDRESSES)),
        ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS)),
        ("FirstAnycastAddress", ctypes.c_void_p),
        ("FirstMulticastAddress", ctypes.c_void_p),
        ("FirstDnsServerAddress", ctypes.c_void_p),
        ("DnsSuffix", ctypes.c_wchar_p),
        ("Description", ctypes.c_wchar_p),
        ("FriendlyName", ctypes.c_wchar_p),
        ("PhysicalAddress", ctypes.c_ubyte * 8),
        ("PhysicalAddressLength", wintypes.ULONG),
        ("Flags", wintypes.DWORD),
        ("Mtu", wintypes.ULONG),
        ("IfType", wintypes.DWORD),
        ("OperStatus", ctypes.c_int),
    ]

    class SOCKADDR_IN(ctypes.Structure):
        _fields_ = [("sin_family", ctypes.c_ushort),
                    ("sin_port", ctypes.c_ushort),
                    ("sin_addr", ctypes.c_ubyte * 4),
                    ("sin_zero", ctypes.c_ubyte * 8)]

    out = []
    try:
        iphlpapi = ctypes.WinDLL("iphlpapi")
        size = wintypes.ULONG(16000)
        buf = None
        ret = 111  # ERROR_BUFFER_OVERFLOW
        for _ in range(3):
            buf = ctypes.create_string_buffer(size.value)
            ret = iphlpapi.GetAdaptersAddresses(
                wintypes.ULONG(2),      # AF_INET
                wintypes.ULONG(0x2 | 0x4 | 0x8),  # skip any/multicast/dns
                None, buf, ctypes.byref(size))
            if ret != 111:
                break
        if ret != 0:
            return []
        p = ctypes.cast(buf, ctypes.POINTER(IP_ADAPTER_ADDRESSES))
        while p:
            a = p.contents
            try:
                if a.OperStatus == 1:   # IfOperStatusUp
                    iface = a.FriendlyName or ""
                    desc = a.Description or ""
                    # 少数中文系统上 FriendlyName 为空，用 Description 兜底
                    if not iface:
                        iface = desc
                    u = a.FirstUnicastAddress
                    while u:
                        ua = u.contents
                        try:
                            sa = ctypes.cast(
                                ua.Address.lpSockaddr,
                                ctypes.POINTER(SOCKADDR_IN)).contents
                            ip = ".".join(str(x) for x in sa.sin_addr)
                            if _is_usable(ip):
                                out.append({
                                    "ip": ip, "iface": iface, "desc": desc,
                                    "iftype": int(a.IfType),
                                })
                        except Exception:
                            pass
                        u = ua.Next
            except Exception:
                pass
            p = a.Next
    except Exception:
        return []
    return out


def _posix_adapters():
    """Linux / Android（内嵌 CPython）：socket.if_nameindex + SIOCGIFADDR。

    ★ 安卓内嵌 CPython 的 socket 模块没有 if_nameindex（编译时没带），
      直接调用会在房主控制台启动时抛 AttributeError；必须先用 getattr
      判断可调用，拿不到就交给 hostname 兜底 / 安卓原生桥补全。
    """
    out = []
    pairs = []
    fn = getattr(socket, "if_nameindex", None)
    if callable(fn):
        try:
            pairs = fn()
        except (OSError, AttributeError):
            pairs = []
    try:
        import fcntl
        import struct
    except ImportError:
        fcntl = None
        struct = None
    s = None
    if fcntl is not None:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        except OSError:
            s = None
    for _, name in pairs:
        if name == "lo" or name.startswith("lo"):
            continue
        ip = None
        if s is not None:
            try:
                req = struct.pack("256s", name.encode("utf-8")[:15])
                res = fcntl.ioctl(s.fileno(), 0x8915, req)  # SIOCGIFADDR
                ip = socket.inet_ntoa(res[20:24])
            except (OSError, ValueError, AttributeError):
                ip = None
        if ip and _is_usable(ip):
            out.append({"ip": ip, "iface": name, "desc": name, "iftype": 0})
    if s is not None:
        try:
            s.close()
        except OSError:
            pass
    return out


def _fallback_hostname():
    """最后兜底：gethostbyname_ex（拿不到网卡名，至少把地址列出来）。"""
    out = []
    fn = getattr(socket, "gethostbyname_ex", None)
    if not callable(fn):
        return out
    try:
        for ip in fn(socket.gethostname())[2]:
            if _is_usable(ip):
                out.append({"ip": ip, "iface": "", "desc": "", "iftype": 0})
    except (OSError, AttributeError):
        pass
    return out


def _classify(raw):
    ip = raw["ip"]
    iface = raw.get("iface") or ""
    desc = raw.get("desc") or ""
    iftype = raw.get("iftype") or 0
    kind, label = _kind_label("", iface, desc)
    if kind is None and iftype:
        if iftype == 71:
            kind, label = "wifi", "Wi-Fi"
        elif iftype == 6:
            kind, label = "lan", "以太网"
        elif iftype == 23:
            kind, label = "cell", "蜂窝"
        elif iftype in (131, 53):
            kind, label = "vpn", "VPN"
    if kind is None:
        try:
            a = ipaddress.IPv4Address(ip)
            if a in ipaddress.ip_network("100.64.0.0/10"):
                kind, label = "vpn", "VPN/共享地址"
            elif a.is_private:
                kind, label = "other", "局域网/校园网"
            else:
                kind, label = "other", "其他 IPv4"
        except ValueError:
            kind, label = "other", "其他"
    return {
        "ip": ip,
        "iface": iface or desc or "网卡",
        "desc": desc if desc != iface else "",
        "kind": kind,
        "label": label,
        "virtual": kind == "virtual",
    }


_PRIORITY = {"wifi": 10, "lan": 20, "hotspot": 25, "other": 30,
             "cell": 60, "vpn": 70, "virtual": 90}


def candidates():
    """返回按推荐顺序排好的 IPv4 候选列表（不含回环 / 169.254）。"""
    raw = []
    if sys.platform.startswith("win"):
        raw = _windows_adapters()
    if not raw:
        raw = _posix_adapters()
    if not raw:
        raw = _fallback_hostname()
    out = []
    seen = set()
    for r in raw:
        ip = r.get("ip")
        if not ip or ip in seen or not _is_usable(ip):
            continue
        seen.add(ip)
        out.append(_classify(r))
    out.sort(key=lambda x: (_PRIORITY.get(x["kind"], 50),
                            x["ip"] not in ("127.0.0.1",),
                            x["iface"]))
    return out


def default_ip(items=None):
    """给房主控制台 / lan_ip() 的默认推荐地址。"""
    items = candidates() if items is None else items
    for x in items:
        if not x.get("virtual") and x.get("kind") in ("wifi", "lan", "hotspot"):
            return x["ip"]
    for x in items:
        if not x.get("virtual"):
            return x["ip"]
    if items:
        return items[0]["ip"]
    # 一个候选都没有：退回老的 UDP 出口探测，再不行就本机回环
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


if __name__ == "__main__":
    for item in candidates():
        print(item)
    print("default:", default_ip())