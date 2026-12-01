"""python test_core.py — проверка чистой логики без БД и сети."""
import ipaddress
import os
import base64
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.core import (CODE_ALPHABET, generate_code, hash_secret, ip_in_nets, normalize_code,
                  parse_uuid, pick_free_ip, valid_code, valid_wg_key)

for _ in range(500):
    c = generate_code()
    assert valid_code(c) and not set(c.replace("-", "")) & set("ILO01"), c
assert valid_code(normalize_code(" ab2c-d3ef ")) is True
for bad in ("AAAA-AAA", "AAAAAAAA", "AAAA_AAAA", "2222-22220", "ILIL-OOOO"):
    assert not valid_code(bad), bad
assert hash_secret("x", "p") == hash_secret("x", "p") != hash_secret("x", "q")

net, srv = ipaddress.ip_network("10.8.0.0/24"), ipaddress.ip_address("10.8.0.1")
assert pick_free_ip(set(), net, srv) == "10.8.0.2"
assert pick_free_ip({"10.8.0.2", "10.8.0.4"}, net, srv) == "10.8.0.3"
assert pick_free_ip({f"10.8.0.{i}" for i in range(2, 255)}, net, srv) is None

assert valid_wg_key(base64.b64encode(os.urandom(32)).decode())
assert not valid_wg_key("short") and not valid_wg_key("!" * 44)
assert parse_uuid("not-uuid") is None and parse_uuid("8f6d6f0e-2f0e-4b53-9f0c-1c2b3a4d5e6f")

nets = [net]
assert ip_in_nets("10.8.0.17", nets) and ip_in_nets("::ffff:10.8.0.17", nets)
assert not ip_in_nets("203.0.113.5", nets) and not ip_in_nets("", nets) and not ip_in_nets("zzz", nets)
print("core OK")
