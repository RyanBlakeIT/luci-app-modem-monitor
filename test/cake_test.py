"""cake stats parsing against real `tc -s qdisc` output (besteffort, ack-filter on upload)."""
import importlib.util, os
from importlib.machinery import SourceFileLoader

here = os.path.dirname(os.path.abspath(__file__))
ld = SourceFileLoader("mm", os.path.join(here, "..", "root", "usr", "bin", "modem-monitor"))
sp = importlib.util.spec_from_loader("mm", ld)
m = importlib.util.module_from_spec(sp)
ld.exec_module(m)

t = m.cake_parse_text(open(os.path.join(here, "cake_sample.txt")).read())
assert t["eth1"] == {"drops": 880, "marks": 15, "backlog": 0, "pk_ms": 0.642, "av_ms": 0.064}, t["eth1"]
assert t["ifb4eth1"]["drops"] == 4989767 and t["ifb4eth1"]["marks"] == 7266 and t["ifb4eth1"]["pk_ms"] == 0.162, t
assert m.sqm_devices("eth1", t) == ("eth1", "ifb4eth1")
j = m.cake_parse_json(open(os.path.join(here, "cake_sample.json")).read())
assert j["eth1"]["drops"] == 880 and j["eth1"]["marks"] == 15 and j["eth1"]["backlog"] == 2707, j  # not 931349 (ack-filter)
assert abs(j["eth1"]["pk_ms"] - 0.879) < 1e-9 and abs(j["eth1"]["av_ms"] - 0.086) < 1e-9, j
print("cake parsing: ok")
