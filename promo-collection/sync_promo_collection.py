"""
Kolekcja PROMOTIONS (menu PROMOCJE) w e-hairshop - automatycznie wg kalendarza akcji.

W czasie akcji: w kolekcji sa produkty z tej akcji (calendar.json).
Poza akcjami: produkty z kolekcji 'fallback' (Outlet) + 'always' (np. zestawy kosmetykow).

Skrypt NIE zmienia produktow (ani cen, ani tagow) - tylko sklad kolekcji PROMOTIONS.
Logowanie do Shopify: client credentials (jak run_campaigns.py), sekrety z GitHub Secrets.

Zmienne srodowiskowe:
  SHOPIFY_STORE_DOMAIN, SHOPIFY_CLIENT_ID, SHOPIFY_CLIENT_SECRET (juz istnieja)
  DRY_RUN=1        -> tylko wypisz co by zmienil, nic nie zapisuj
  NOW_OVERRIDE     -> np. "2027-01-12 10:00" (czas PL), do testow
Bezpieczniki: jesli cokolwiek sie nie uda (kolekcja/produkt nie istnieje, blad Shopify,
pusty wynik), skrypt konczy z bledem i NIC nie zmienia - kolekcja zostaje taka jak byla.
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

WARSAW = ZoneInfo("Europe/Warsaw")
CALENDAR_PATH = Path(__file__).with_name("calendar.json")
API_VERSION = os.environ.get("SHOPIFY_API_VERSION", "2026-10")
CHUNK = 100
SOURCE_TITLE = "Automatyczne (skrypt promocji)"
SOURCE_DESC = "Produkty ustawia skrypt wg kalendarza akcji. Nie edytuj recznie."


# ---------- logika czysta (testowalna bez Shopify) ----------

def parse_pl(text, end=False):
    dt = datetime.strptime(text.strip(), "%d.%m.%Y %H:%M").replace(tzinfo=WARSAW)
    if end:
        dt += timedelta(seconds=59)  # koniec o 23:59 trwa do 23:59:59
    return dt


def active_events(calendar, now):
    out = []
    for ev in calendar["events"]:
        if not (ev.get("collections") or ev.get("products")):
            continue  # akcja czeka na produkty (np. kosmetyki od Domi)
        if parse_pl(ev["start"]) <= now <= parse_pl(ev["end"], end=True):
            out.append(ev)
    return out


def desired_ids(calendar, now, resolve_collection, resolve_product):
    """Zwraca (zestaw id produktow, opis trybu). resolve_* sa funkcjami handle -> lista id."""
    events = active_events(calendar, now)
    ids = set()
    if events:
        for ev in events:
            for h in ev.get("collections", []):
                ids |= set(resolve_collection(h))
            for h in ev.get("products", []):
                ids |= set(resolve_product(h))
        mode = "AKCJA: " + "; ".join(f"nr {e['nr']} {e['name']}" for e in events)
    else:
        for h in calendar.get("fallback_collections", []):
            ids |= set(resolve_collection(h))
        mode = "BRAK AKCJI: " + ", ".join(calendar.get("fallback_collections", []))
    for h in calendar.get("always_collections", []):
        ids |= set(resolve_collection(h))
    for h in calendar.get("always_products", []):
        ids |= set(resolve_product(h))
    return ids, mode


def diff(current, desired):
    return sorted(desired - current), sorted(current - desired)


# ---------- Shopify ----------

def _token():
    import requests
    r = requests.post(
        f"https://{os.environ['SHOPIFY_STORE_DOMAIN']}/admin/oauth/access_token",
        data={"grant_type": "client_credentials",
              "client_id": os.environ["SHOPIFY_CLIENT_ID"],
              "client_secret": os.environ["SHOPIFY_CLIENT_SECRET"]},
        timeout=30)
    r.raise_for_status()
    return r.json()["access_token"]


class Shopify:
    def __init__(self):
        import requests
        self.requests = requests
        self.url = f"https://{os.environ['SHOPIFY_STORE_DOMAIN']}/admin/api/{API_VERSION}/graphql.json"
        self.token = _token()

    def gql(self, query, variables=None):
        for attempt in range(1, 6):
            try:
                r = self.requests.post(
                    self.url, json={"query": query, "variables": variables or {}},
                    headers={"X-Shopify-Access-Token": self.token}, timeout=30)
            except self.requests.exceptions.RequestException as e:
                if attempt == 5:
                    raise
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 401 and attempt == 1:
                self.token = _token()
                continue
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 5:
                time.sleep(2 ** attempt)
                continue
            r.raise_for_status()
            data = r.json()
            if "errors" in data:
                throttled = any((e.get("extensions") or {}).get("code") == "THROTTLED"
                                for e in data["errors"] if isinstance(e, dict))
                if throttled and attempt < 5:
                    time.sleep(2 ** attempt)
                    continue
                raise RuntimeError(f"GraphQL error: {data['errors']}")
            return data["data"]

    def collection_by_handle(self, handle):
        d = self.gql('query($q:String!){collections(first:2,query:$q){nodes{id handle}}}',
                     {"q": f"handle:{handle}"})
        nodes = [n for n in d["collections"]["nodes"] if n["handle"] == handle]
        if len(nodes) != 1:
            raise RuntimeError(f"Kolekcja '{handle}': znaleziono {len(nodes)} (oczekiwano 1)")
        return nodes[0]["id"]

    def collection_product_ids(self, cid):
        ids, after = [], None
        while True:
            d = self.gql(
                'query($id:ID!,$after:String){collection(id:$id){products(first:100,after:$after)'
                '{pageInfo{hasNextPage endCursor} nodes{id}}}}', {"id": cid, "after": after})
            p = d["collection"]["products"]
            ids += [n["id"] for n in p["nodes"]]
            if not p["pageInfo"]["hasNextPage"]:
                return ids
            after = p["pageInfo"]["endCursor"]

    def product_id_by_handle(self, handle):
        d = self.gql('query($h:String!){productByIdentifier(identifier:{handle:$h}){id}}', {"h": handle})
        if not d["productByIdentifier"]:
            raise RuntimeError(f"Produkt '{handle}' nie istnieje")
        return [d["productByIdentifier"]["id"]]

    def target_source_id(self, cid):
        d = self.gql('query($id:ID!){collection(id:$id){sources{__typename ... on CollectionConditionsSource{id}}}}',
                     {"id": cid})
        for s in d["collection"]["sources"]:
            if s.get("id"):
                return s["id"]
        return None

    def update(self, cid, source_id, add, remove):
        mut = ('mutation($c:CollectionUpdateInput!){collectionUpdate(collection:$c)'
               '{userErrors{field message}}}')
        def run(c):
            d = self.gql(mut, {"c": c})
            errs = d["collectionUpdate"]["userErrors"]
            if errs:
                raise RuntimeError(f"collectionUpdate: {errs}")
        if source_id is None:
            first, add = add[:CHUNK], add[CHUNK:]
            run({"id": cid, "sourcesToCreate": [{"source": {
                "title": SOURCE_TITLE, "description": SOURCE_DESC,
                "inclusion": {"selections": [{"productId": i} for i in first]}}}]})
            source_id = self.target_source_id(cid)
        for i in range(0, len(add), CHUNK):
            run({"id": cid, "sourcesToUpdate": [{"condition": {"id": source_id, "inclusion": {
                "selectionsToAdd": [{"productId": x} for x in add[i:i + CHUNK]]}}}]})
        for i in range(0, len(remove), CHUNK):
            run({"id": cid, "sourcesToUpdate": [{"condition": {"id": source_id, "inclusion": {
                "selectionsToRemove": [{"productId": x} for x in remove[i:i + CHUNK]]}}}]})


def main():
    calendar = json.loads(CALENDAR_PATH.read_text(encoding="utf-8"))
    dry = os.environ.get("DRY_RUN") == "1"
    override = os.environ.get("NOW_OVERRIDE")
    now = (datetime.strptime(override, "%Y-%m-%d %H:%M").replace(tzinfo=WARSAW)
           if override else datetime.now(WARSAW))

    sh = Shopify()
    cache = {}
    def rc(h):
        if h not in cache:
            cache[h] = sh.collection_product_ids(sh.collection_by_handle(h))
        return cache[h]
    def rp(h):
        return sh.product_id_by_handle(h)

    desired, mode = desired_ids(calendar, now, rc, rp)
    if not desired:
        raise RuntimeError("Wynik pusty - przerywam, kolekcja bez zmian (zabezpieczenie)")

    cid = sh.collection_by_handle(calendar["collection_handle"])
    current = set(sh.collection_product_ids(cid))
    add, remove = diff(current, desired)
    print(f"[{now:%Y-%m-%d %H:%M} PL] {mode}")
    print(f"W kolekcji: {len(current)}, ma byc: {len(desired)}, do dodania: {len(add)}, do usuniecia: {len(remove)}")
    if not add and not remove:
        print("Bez zmian.")
        return
    if dry:
        print("DRY_RUN - nic nie zapisuje.")
        return
    sh.update(cid, sh.target_source_id(cid), add, remove)
    after = len(sh.collection_product_ids(cid))
    if after != len(desired):
        raise RuntimeError(f"Po zmianie w kolekcji {after} produktow, oczekiwano {len(desired)}")
    print(f"Gotowe: {after} produktow w kolekcji.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[KRYTYCZNY BLAD] {e}", file=sys.stderr)
        sys.exit(1)
