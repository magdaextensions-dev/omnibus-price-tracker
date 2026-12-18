"""Test logiki kalendarza bez Shopify: python3 test_logic.py"""
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import sync_promo_collection as s

W = ZoneInfo("Europe/Warsaw")
cal = json.loads(Path(__file__).with_name("calendar.json").read_text(encoding="utf-8"))
fake_c = lambda h: {f"c:{h}:{i}" for i in range(3)}
fake_p = lambda h: {f"p:{h}"}
def at(t): return datetime.strptime(t, "%Y-%m-%d %H:%M").replace(tzinfo=W)
def run(t): return s.desired_ids(cal, at(t), fake_c, fake_p)

# poza akcjami -> outlet
ids, mode = run("2027-01-04 12:00"); assert mode.startswith("BRAK") and any(i.startswith("c:outlet") for i in ids) and all(i.startswith(("c:outlet","c:jesienne","p:natural-tape")) for i in ids), mode
# 11.01 00:00 jeszcze nie, 00:01 juz
assert run("2027-01-11 00:00")[1].startswith("BRAK")
assert "extendme-hair" in str(run("2027-01-11 00:01")[0])
# koniec 14.01 23:59 jeszcze trwa, 15.01 00:00 juz nie
assert "extendme-hair" in str(run("2027-01-14 23:59")[0])
assert run("2027-01-15 00:00")[1].startswith("BRAK")
# prezent 18-24.01 nie jest w kalendarzu, ale akcesoria 2+2 tak
assert "promo-extensions-accessories" in str(run("2027-01-20 10:00")[0])
# careMe (produkty po handle)
_i = run("2027-02-20 10:00")[0]; assert {"p:careme-moisturising-conditioner", "p:tip-serum"} <= _i and not any(i.startswith("c:") for i in _i)
# zbieg akcji: Black Week = 3 kolekcje
ids, mode = run("2027-11-25 10:00"); assert mode.count("nr ") == 3, mode
# czas letni: 29.11 to czas zimowy, 10.10 jeszcze letni - granica 00:01 PL
assert "3-1" in str(run("2027-11-29 00:01")[0]) and run("2027-11-30 00:00")[1].startswith("BRAK")
# akcja bez produktow (nr 15) jest pomijana
assert run("2027-07-28 10:00")[1].startswith("BRAK")
# diff
assert s.diff({"a", "b"}, {"b", "c"}) == (["c"], ["a"])
# kazda akcja z kalendarza ma poprawne daty i start < koniec
for e in cal["events"]:
    assert s.parse_pl(e["start"]) < s.parse_pl(e["end"], True), e
print("OK: wszystkie testy logiki przeszly,", len(cal["events"]), "wydarzen w kalendarzu")
# grudzien 2026: swiateczne akcje
ids, mode = run("2026-12-18 11:00"); assert mode.count("nr ") == 3, mode
assert "extendme-hair" in str(ids) and "3-1-tape-in" in str(ids) and "p:gentleme" in ids
ids, mode = run("2026-12-21 00:00"); assert mode.count("nr ") == 1 and "nr 103" in mode, mode
assert run("2026-12-24 00:00")[1].startswith("BRAK")
print("OK: testy grudnia 2026")
# sayhair stale w kolekcji; outlet + jesienne tylko gdy brak akcji
ids, mode = run("2026-12-22 10:00"); assert any(i.startswith("p:natural-tape") for i in ids) and not any(i.startswith("c:outlet") for i in ids), mode
ids, mode = run("2026-12-29 10:00"); assert mode.startswith("BRAK") and any(i.startswith("c:outlet") for i in ids) and any(i.startswith("c:jesienne") for i in ids) and any(i.startswith("p:natural-tape") for i in ids)
print("OK: sayhair + outlet")
