"""
Automatyzacja kampanii cenowych dla e-hairshop.
Czyta kampanie z opublikowanego arkusza Google (CSV), rozwiazuje konflikty
priorytetow, i aktualizuje ceny wariantow w Shopify przez Admin API GraphQL.

Logowanie do Shopify: ten sam mechanizm co w omnibus-price-tracker
(OAuth client credentials grant) - token jest automatycznie pobierany
i odnawiany co 24h, nie trzeba go recznie ustawiac.

Wymagane zmienne srodowiskowe (ustawiane jako GitHub Secrets):
  SHOPIFY_STORE_DOMAIN   -> np. c2cae8-b1.myshopify.com (juz istnieje)
  SHOPIFY_CLIENT_ID      -> juz istnieje (to samo co dla Omnibusa)
  SHOPIFY_CLIENT_SECRET  -> juz istnieje (to samo co dla Omnibusa)
  SHEET_CSV_URL          -> nowy sekret, link "Publikuj w internecie -> CSV"
"""

import csv
import io
import os
import sys
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

STORE_DOMAIN = os.environ["SHOPIFY_STORE_DOMAIN"]
CLIENT_ID = os.environ["SHOPIFY_CLIENT_ID"]
CLIENT_SECRET = os.environ["SHOPIFY_CLIENT_SECRET"]
SHEET_CSV_URL = os.environ["SHEET_CSV_URL"]
# Wersja API Shopify. Shopify wycofuje wersje po ok. 12 miesiacach (2025-01 juz nie jest
# obslugiwana), wiec trzeba ja aktualizowac raz na kilka miesiecy. Mozna ja zmienic bez
# edycji kodu, ustawiajac zmienna srodowiskowa SHOPIFY_API_VERSION.
API_VERSION = os.environ.get("SHOPIFY_API_VERSION", "2026-10")

GRAPHQL_URL = f"https://{STORE_DOMAIN}/admin/api/{API_VERSION}/graphql.json"
TOKEN_URL = f"https://{STORE_DOMAIN}/admin/oauth/access_token"
WARSAW = ZoneInfo("Europe/Warsaw")

META_NAMESPACE = "campaigns"
META_ORIGINAL_PRICE = "original_price"
META_ORIGINAL_COMPARE = "original_compare_at_price"
META_ACTIVE_CAMPAIGN = "active_campaign_name"
META_CAMPAIGN_PRICE = "campaign_price"  # cena ustawiona przez skrypt - pozwala wykryc reczna zmiane ceny

_access_token = None
_version_warned = False
# Pamiec podreczna w obrebie jednego uruchomienia: ten sam produkt/kolekcja
# wystepujacy w kilku kampaniach jest pobierany ze Shopify tylko raz.
_target_cache = {}


def get_access_token():
    """Pobiera nowy token dostepu metoda client_credentials (jak Omnibus).
    Token jest wazny 24h, ale poniewaz Action uruchamia sie co 5 minut,
    prosciej i bezpieczniej jest pobierac swiezy token przy kazdym uruchomieniu
    niz go cache'owac miedzy uruchomieniami."""
    global _access_token
    if _access_token:
        return _access_token
    resp = requests.post(
        TOKEN_URL,
        data={
            "grant_type": "client_credentials",
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
        },
        timeout=30,
    )
    print(f"[DIAG] Token endpoint status: {resp.status_code}")
    try:
        body = resp.json()
    except Exception:
        body = {}
    if resp.status_code != 200:
        print(f"[DIAG] Token endpoint body: {body}")
    resp.raise_for_status()
    print(f"[DIAG] Token scope przyznany: {body.get('scope')}, wygasa za (s): {body.get('expires_in')}")
    _access_token = body["access_token"]
    # Uwaga: repozytorium jest publiczne, wiec logi tez. Nie wypisujemy zadnej czesci tokena.
    return _access_token


def graphql(query, variables=None):
    """Wysyla zapytanie do Shopify. Przy chwilowych bledach (503, 502, 504, 500,
    429, utrata polaczenia, throttling) ponawia probe kilka razy z rosnaca przerwa,
    zeby jednorazowa awaria po stronie Shopify nie przewracala calego uruchomienia."""
    global _access_token, _version_warned
    max_attempts = 5
    token_refreshed = False
    for attempt in range(1, max_attempts + 1):
        token = get_access_token()
        try:
            resp = requests.post(
                GRAPHQL_URL,
                json={"query": query, "variables": variables or {}},
                headers={
                    "X-Shopify-Access-Token": token,
                    "Content-Type": "application/json",
                },
                timeout=30,
            )
        except requests.exceptions.RequestException as e:
            if attempt == max_attempts:
                raise
            wait = 2 ** attempt
            print(f"[RETRY] Blad polaczenia ({e}), proba {attempt}/{max_attempts}, czekam {wait}s")
            time.sleep(wait)
            continue
        if resp.status_code == 401 and not token_refreshed:
            # Token mogl wygasnac w trakcie dlugiego przebiegu - odnawiamy raz i probujemy ponownie.
            print("[DIAG] GraphQL status: 401 - odnawiam token")
            _access_token = None
            token_refreshed = True
            continue
        if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts:
            wait = 2 ** attempt
            try:
                wait = max(wait, int(float(resp.headers.get("Retry-After", 0))))
            except ValueError:
                pass
            print(f"[RETRY] GraphQL status {resp.status_code}, proba {attempt}/{max_attempts}, czekam {wait}s")
            time.sleep(wait)
            continue
        if resp.status_code != 200:
            print(f"[DIAG] GraphQL status: {resp.status_code}, body: {resp.text[:500]}")
        resp.raise_for_status()
        served_version = resp.headers.get("X-Shopify-API-Version")
        if served_version and served_version != API_VERSION and not _version_warned:
            # Shopify obsluzyl zapytanie inna wersja niz zadana (wersja wycofana).
            print(f"[UWAGA] Zadana wersja API: {API_VERSION}, Shopify uzyl: {served_version}. Zaktualizuj API_VERSION.")
            _version_warned = True
        data = resp.json()
        if "errors" in data:
            retryable_codes = ("THROTTLED", "INTERNAL_SERVER_ERROR", "SERVICE_UNAVAILABLE", "TIMEOUT")
            transient = any(
                (err.get("extensions") or {}).get("code") in retryable_codes
                for err in data["errors"] if isinstance(err, dict)
            )
            if transient and attempt < max_attempts:
                wait = 2 ** attempt
                print(f"[RETRY] Shopify chwilowy blad GraphQL, proba {attempt}/{max_attempts}, czekam {wait}s")
                time.sleep(wait)
                continue
            raise RuntimeError(f"GraphQL error: {data['errors']}")
        return data["data"]

def fetch_sheet_csv():
    """Pobiera arkusz z Google. Przy chwilowych bledach (5xx, 429, utrata polaczenia,
    pusta odpowiedz albo strona HTML zamiast CSV) ponawia probe z rosnaca przerwa.
    Jesli sie nie uda, rzuca wyjatek - NIE zwraca pustej listy, bo pusty arkusz
    zostalby potraktowany jak 'brak kampanii' i skonczylby trwajace promocje."""
    max_attempts = 5
    for attempt in range(1, max_attempts + 1):
        problem = None
        try:
            resp = requests.get(SHEET_CSV_URL, timeout=30)
            if resp.status_code in (429, 500, 502, 503, 504):
                problem = f"status {resp.status_code}"
            else:
                resp.raise_for_status()
                text = resp.text
                if "Nazwa kampanii" not in text.split("\n", 1)[0]:
                    problem = "odpowiedz nie wyglada jak arkusz CSV (brak naglowka)"
                else:
                    return text
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            problem = f"blad polaczenia ({e})"
        if attempt == max_attempts:
            raise RuntimeError(f"Nie udalo sie pobrac arkusza po {max_attempts} probach: {problem}")
        wait = 2 ** attempt
        print(f"[RETRY] Arkusz Google: {problem}, proba {attempt}/{max_attempts}, czekam {wait}s")
        time.sleep(wait)


def fetch_campaigns():
    csv_text = fetch_sheet_csv().lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(csv_text))
    campaigns = []
    for row in reader:
        name = (row.get("Nazwa kampanii") or "").strip()
        if not name or name.upper().startswith("PRZYKLAD") or name.upper().startswith("PRZYKŁAD"):
            continue
        try:
            start = parse_pl_datetime(row["Start (czas PL)"])
            end = parse_pl_datetime(row["Koniec (czas PL)"])
        except Exception as e:
            print(f"[UWAGA] Kampania '{name}': nie mozna sparsowac dat ({e}) - pomijam")
            continue

        target_type = (row.get("Typ celu") or "").strip()
        target_raw = (row.get("Cel (kolekcja lub produkty)") or "").strip()
        discount_type = (row.get("Typ rabatu") or "").strip()
        value_raw = (row.get("Wartosc rabatu") or "").strip()
        priority_raw = (row.get("Priorytet (opcjonalnie)") or "").strip()

        if not target_type or not target_raw or not discount_type or not value_raw:
            print(f"[UWAGA] Kampania '{name}': brakuje wymaganych pol - pomijam")
            continue

        try:
            value = float(value_raw.replace(",", "."))
        except ValueError:
            print(f"[UWAGA] Kampania '{name}': nieprawidlowa wartosc rabatu '{value_raw}' - pomijam")
            continue

        priority = None
        if priority_raw:
            try:
                priority = float(priority_raw.replace(",", "."))
            except ValueError:
                pass

        campaigns.append({
            "name": name,
            "target_type": target_type,
            "target_raw": target_raw,
            "discount_type": discount_type,
            "value": value,
            "priority": priority,
            "start": start,
            "end": end,
        })
    return campaigns


def parse_pl_datetime(text):
    text = text.strip()
    formats = [
        "%d.%m.%Y %H:%M",
        "%d.%m.%Y %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%m/%d/%Y %H:%M",
        "%m/%d/%Y %H:%M:%S",
    ]
    for fmt in formats:
        try:
            dt = datetime.strptime(text, fmt)
            return dt.replace(tzinfo=WARSAW).astimezone(timezone.utc)
        except ValueError:
            continue
    raise ValueError(f"Nierozpoznany format daty: '{text}'")


PRODUCT_QUERY = """
query getProduct($handle: String!) {
  productByIdentifier(identifier: {handle: $handle}) {
    id
    handle
    variants(first: 100) {
      edges {
        node {
          id
          title
          price
          compareAtPrice
          metafields(namespace: "campaigns", first: 10) {
            edges { node { key value } }
          }
        }
      }
    }
  }
}
"""

COLLECTION_QUERY = """
query getCollection($handle: String!, $cursor: String) {
  collectionByIdentifier(identifier: {handle: $handle}) {
    id
    products(first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      edges {
        node {
          id
          handle
          variants(first: 100) {
            edges {
              node {
                id
                title
                price
                compareAtPrice
                metafields(namespace: "campaigns", first: 10) {
                  edges { node { key value } }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""


def variant_metafields_dict(node):
    result = {}
    for edge in node["metafields"]["edges"]:
        result[edge["node"]["key"]] = edge["node"]["value"]
    return result


def resolve_target(target_type, target_raw):
    """Zwraca liste wariantow: [{variant_id, price, compare_at_price, metafields}].
    Wynik jest zapamietywany w obrebie uruchomienia (ten sam cel w kilku kampaniach
    = jedno zapytanie do Shopify)."""
    key = (target_type.strip().lower(), target_raw.strip())
    if key not in _target_cache:
        _target_cache[key] = _resolve_target_uncached(target_type, target_raw)
    return _target_cache[key]


def _resolve_target_uncached(target_type, target_raw):
    variants = []
    if target_type.lower() == "kolekcja":
        handle = target_raw.strip()
        cursor = None
        while True:
            data = graphql(COLLECTION_QUERY, {"handle": handle, "cursor": cursor})
            coll = data.get("collectionByIdentifier")
            if not coll:
                print(f"[UWAGA] Nie znaleziono kolekcji o handle '{handle}'")
                return []
            for edge in coll["products"]["edges"]:
                product = edge["node"]
                for vedge in product["variants"]["edges"]:
                    v = vedge["node"]
                    variants.append({
                        "variant_id": v["id"],
                        "product_id": product["id"],
                        "price": float(v["price"]),
                        "compare_at_price": float(v["compareAtPrice"]) if v["compareAtPrice"] else None,
                        "metafields": variant_metafields_dict(v),
                    })
            if not coll["products"]["pageInfo"]["hasNextPage"]:
                break
            cursor = coll["products"]["pageInfo"]["endCursor"]
    else:
        # Produkty: lista "handle" albo "handle:nazwa_wariantu" po przecinku
        entries = [e.strip() for e in target_raw.split(",") if e.strip()]
        for entry in entries:
            if ":" in entry:
                handle, variant_title = entry.split(":", 1)
                handle = handle.strip()
                variant_title = variant_title.strip()
            else:
                handle, variant_title = entry.strip(), None

            data = graphql(PRODUCT_QUERY, {"handle": handle})
            product = data.get("productByIdentifier")
            if not product:
                print(f"[UWAGA] Nie znaleziono produktu o handle '{handle}'")
                continue
            for vedge in product["variants"]["edges"]:
                v = vedge["node"]
                if variant_title and v["title"].strip().lower() != variant_title.lower():
                    continue
                variants.append({
                    "variant_id": v["id"],
                    "product_id": product["id"],
                    "price": float(v["price"]),
                    "compare_at_price": float(v["compareAtPrice"]) if v["compareAtPrice"] else None,
                    "metafields": variant_metafields_dict(v),
                })
    return variants


def compute_discounted_price(base_price, discount_type, value):
    dt = discount_type.lower()
    if dt == "procent":
        return round(base_price * (1 - value / 100), 2)
    if dt == "nowa cena":
        return round(value, 2)
    if dt == "stała kwota rabatu" or dt == "stala kwota rabatu":
        return round(max(base_price - value, 0), 2)
    raise ValueError(f"Nieznany typ rabatu: {discount_type}")


VARIANT_UPDATE_MUTATION = """
mutation updateVariants($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkUpdate(productId: $productId, variants: $variants) {
    userErrors { field message }
  }
}
"""


def apply_update(product_id, variant_id, price, compare_at_price, metafields_input):
    variant_payload = {
        "id": variant_id,
        "price": f"{price:.2f}",
    }
    if compare_at_price is not None:
        variant_payload["compareAtPrice"] = f"{compare_at_price:.2f}"
    else:
        variant_payload["compareAtPrice"] = None
    if metafields_input:
        variant_payload["metafields"] = metafields_input

    result = graphql(VARIANT_UPDATE_MUTATION, {
        "productId": product_id,
        "variants": [variant_payload],
    })
    errors = result["productVariantsBulkUpdate"]["userErrors"]
    if errors:
        print(f"[BLAD] Wariant {variant_id}: {errors}")
        return False
    return True


METAFIELDS_DELETE_MUTATION = """
mutation deleteMetafields($metafields: [MetafieldIdentifierInput!]!) {
  metafieldsDelete(metafields: $metafields) {
    userErrors { field message }
  }
}
"""


def delete_campaign_metafields(variant_ids):
    """Usuwa znaczniki kampanii (nazwe kampanii i cene kampanijna) z wariantow.
    Wpisanie pustego tekstu NIE kasuje metafielda w Shopify - trzeba go usunac.
    Dzieki temu zakonczona kampania nie jest 'konczona' od nowa co 5 minut."""
    failed = 0
    ids = list(variant_ids)
    for i in range(0, len(ids), 25):
        chunk = ids[i:i + 25]
        identifiers = []
        for vid in chunk:
            for key in (META_ACTIVE_CAMPAIGN, META_CAMPAIGN_PRICE):
                identifiers.append({"ownerId": vid, "namespace": META_NAMESPACE, "key": key})
        try:
            result = graphql(METAFIELDS_DELETE_MUTATION, {"metafields": identifiers})
            errors = result["metafieldsDelete"]["userErrors"]
            if errors:
                failed += len(chunk)
                print(f"[BLAD] Usuwanie znacznikow kampanii: {errors}")
        except Exception as e:
            failed += len(chunk)
            print(f"[BLAD] Usuwanie znacznikow kampanii nie powiodlo sie: {e}")
    return failed


def main():
    now = datetime.now(timezone.utc)
    campaigns = fetch_campaigns()
    print(f"Wczytano {len(campaigns)} kampanii z arkusza.")

    # variant_id -> lista aktywnych kampanii ktore go dotycza
    variant_active_campaigns = {}
    # variant_id -> dane wariantu (do ponownego uzycia, unikamy duplikatow zapytan)
    variant_data_cache = {}

    for c in campaigns:
        is_active = c["start"] <= now <= c["end"]
        variants = resolve_target(c["target_type"], c["target_raw"])
        for v in variants:
            vid = v["variant_id"]
            variant_data_cache[vid] = v
            if is_active:
                variant_active_campaigns.setdefault(vid, []).append(c)

    touched = 0
    to_clear = []  # warianty, ktorym po zakonczeniu kampanii trzeba skasowac znaczniki
    for vid, vdata in variant_data_cache.items():
        active_list = variant_active_campaigns.get(vid, [])
        meta = vdata["metafields"]
        stored_original_price = meta.get(META_ORIGINAL_PRICE)
        stored_original_compare = meta.get(META_ORIGINAL_COMPARE)

        active_flag = meta.get(META_ACTIVE_CAMPAIGN)
        stored_campaign_price = meta.get(META_CAMPAIGN_PRICE)
        current_price = vdata["price"]

        if active_list:
            def sort_key(camp):
                prio = camp["priority"] if camp["priority"] is not None else float("inf")
                return (prio, -camp["value"])
            winner = sorted(active_list, key=sort_key)[0]

            # Zapisana cena pierwotna jest wazna TYLKO gdy kampania faktycznie trwa
            # (jest znacznik). Pozostalosc po starej kampanii nie moze byc podstawa
            # nowej obnizki - wtedy liczymy od aktualnej ceny regularnej ze sklepu.
            campaign_running = bool(active_flag) and stored_original_price is not None
            manual_change = False
            if campaign_running:
                base_price = float(stored_original_price)
                base_compare = float(stored_original_compare) if stored_original_compare else None
                if stored_campaign_price is not None and abs(current_price - float(stored_campaign_price)) >= 0.005:
                    # Cena zostala zmieniona recznie w trakcie kampanii (np. nowa cena
                    # od producenta) - to jest nowa cena regularna, nie nadpisujemy jej.
                    manual_change = True
                    base_price = current_price
                    print(f"RECZNA ZMIANA CENY w trakcie kampanii: wariant {vid}: {stored_campaign_price} -> {current_price}, przyjmuje {current_price} jako nowa cene regularna")
            else:
                base_price = current_price
                base_compare = vdata["compare_at_price"]

            new_price = compute_discounted_price(base_price, winner["discount_type"], winner["value"])

            if campaign_running and not manual_change and \
               abs(float(stored_original_price) - base_price) < 0.005 and \
               abs(current_price - new_price) < 0.005 and \
               active_flag == winner["name"]:
                continue  # juz ustawione poprawnie, nic do zrobienia

            metafields_input = [
                {"namespace": META_NAMESPACE, "key": META_ORIGINAL_PRICE,
                 "type": "number_decimal", "value": f"{base_price:.2f}"},
                {"namespace": META_NAMESPACE, "key": META_ACTIVE_CAMPAIGN,
                 "type": "single_line_text_field", "value": winner["name"]},
                {"namespace": META_NAMESPACE, "key": META_CAMPAIGN_PRICE,
                 "type": "number_decimal", "value": f"{new_price:.2f}"},
            ]
            if base_compare is not None:
                metafields_input.append({
                    "namespace": META_NAMESPACE, "key": META_ORIGINAL_COMPARE,
                    "type": "number_decimal", "value": f"{base_compare:.2f}"
                })

            print(f"START/UPDATE: wariant {vid} -> {new_price} (kampania '{winner['name']}')")
            apply_update(vdata["product_id"], vid, new_price, base_price, metafields_input)
            touched += 1

        else:
            if active_flag:
                # Byla aktywna kampania, teraz sie skonczyla -> przywracamy cene.
                restore_price = float(stored_original_price) if stored_original_price else current_price
                restore_compare = float(stored_original_compare) if stored_original_compare else None
                if stored_campaign_price is not None and abs(current_price - float(stored_campaign_price)) >= 0.005:
                    # Cena zmieniona recznie w trakcie kampanii - zostawiamy ja.
                    restore_price = current_price
                    print(f"KONIEC KAMPANII: wariant {vid}: cena zmieniona recznie ({current_price}), nie nadpisuje")
                current_compare = vdata["compare_at_price"]
                price_same = abs(current_price - restore_price) < 0.005
                compare_same = (current_compare is None and restore_compare is None) or \
                    (current_compare is not None and restore_compare is not None
                     and abs(current_compare - restore_compare) < 0.005)
                ok = True
                if price_same and compare_same:
                    print(f"KONIEC KAMPANII: wariant {vid} -> cena {restore_price} juz poprawna, czyszcze tylko znacznik")
                else:
                    print(f"KONIEC KAMPANII: wariant {vid} -> przywracam {restore_price}")
                    ok = apply_update(vdata["product_id"], vid, restore_price, restore_compare, None)
                    touched += 1
                if ok:
                    to_clear.append(vid)

    if to_clear:
        failed = delete_campaign_metafields(to_clear)
        print(f"Wyczyszczono znaczniki kampanii: {len(to_clear) - failed} wariantow.")

    print(f"Zakonczono. Zmodyfikowano {touched} wariantow.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[KRYTYCZNY BLAD] {e}", file=sys.stderr)
        sys.exit(1)
