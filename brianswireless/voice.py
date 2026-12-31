"""Writes the Kamailio settings for calls and texts."""
import ipaddress
import os
import pathlib
import re

HERE = pathlib.Path(__file__).with_name("voice")
TABLES = {
    "version": "table_name(string) table_version(int)\ns_cscf:6\ns_cscf_capabilities:7\nnds_trusted_domains:1\n",
    "nds_trusted_domains": "id(int) trusted_domain(string)\n",
    "s_cscf": "id(int) name(string) s_cscf_uri(string)\n1:S-CSCF:sip\\:@SCSCF@\\:6060\n",
    "s_cscf_capabilities": "id(int) id_s_cscf(int) capability(int)\n1:1:0\n2:1:1\n",
}


def ims_domain(cfg):
    return f"ims.mnc{cfg['mnc'].zfill(3)}.mcc{cfg['mcc']}.3gppnetwork.org"


def named(text):
    name, _, ip = text.partition("=")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", name):
        raise ValueError(f"{text}: write it as name=address")
    return name, str(ipaddress.ip_address(ip))


def make(folder, cfg, pcscf, icscf, scscf, sms, trunk="", emergency="", realm="localdomain",
         hss="hss.localdomain=127.0.0.8", ocs="ocs.localdomain=127.0.0.1", ipsec=True):
    """Create `folder` with one config per server. `trunk` and `emergency` are SIP addresses, host:port."""
    for ip in (pcscf, icscf, scscf, sms):
        if ipaddress.ip_address(ip).version != 4:
            raise ValueError("the voice servers need IPv4 addresses")
    if len({pcscf, icscf, scscf, sms}) != 4:
        raise ValueError("each voice server needs an address of its own")
    for far in (trunk, emergency):
        if far and not re.fullmatch(r"[A-Za-z0-9.-]+(:\d+)?", far):
            raise ValueError(f"{far}: write it as host or host:port")
    (hss, hss_ip), (ocs, ocs_ip) = named(hss), named(ocs)
    folder = pathlib.Path(folder).resolve()
    if not re.fullmatch(r"[\w./-]+", str(folder)):
        raise ValueError("the folder's path may hold only letters, digits, dots, dashes and slashes")
    os.makedirs(folder / "icscf-db")
    host = trunk.split(":")[0]
    known = bool(re.fullmatch(r"[\d.]+", host))   # calls coming in are accepted from a fixed address only
    values = {"NAME": re.sub(r"[^\w -]", "", cfg["carrier_name"]), "DOMAIN": ims_domain(cfg), "DIR": folder, "RUN": folder,
              "PCSCF": pcscf, "ICSCF": icscf, "SCSCF": scscf, "SMS": sms, "TRUNK": trunk, "EMERGENCY": emergency,
              "TRUNK_TEST": f"|| src_ip == {host}" if known else "", "REALM": realm, "HSS_NAME": hss, "OCS_NAME": ocs,
              "SCSCF_NAME": f"scscf.{realm}"}

    def fill(text, **more):
        return re.sub(r"@([A-Z_]+)@", lambda m: str({**values, **more}[m[1]]), text)
    common = (HERE / "common.cfg").read_text()
    for name in ("pcscf", "icscf", "scscf"):
        head = common.replace("#!KAMAILIO\n", "#!KAMAILIO\n#!define WITH_IPSEC\n") if ipsec and name == "pcscf" else common
        (folder / f"{name}.cfg").write_text(fill(head + "\n" + (HERE / f"{name}.cfg").read_text()))
    peer = (HERE / "peer.xml").read_text()
    (folder / "icscf.xml").write_text(fill(peer, SELF=f"icscf.{realm}", IP=icscf, PORT=3869, MORE=""))
    (folder / "scscf.xml").write_text(fill(peer, SELF=f"scscf.{realm}", IP=scscf, PORT=3870,
                                           MORE=f'<Peer FQDN="{ocs}" Realm="{realm}" port="3868"/>'))
    (folder / "hosts").write_text(f"{hss_ip} {hss}\n{ocs_ip} {ocs}\n")
    for table, text in TABLES.items():
        (folder / "icscf-db" / table).write_text(fill(text))
    return values["DOMAIN"]
