"""Component search for each supplier, returned in one common shape. Keys come from environment variables:
DIGIKEY_CLIENT_ID, DIGIKEY_CLIENT_SECRET, MOUSER_API_KEY, ELEMENT14_API_KEY (LCSC needs none)."""
import json, os, time, urllib.parse, urllib.request
import core

def _get(url, body=None, headers=None, form=None):
    headers = {"User-Agent": "design-agent/0.3", "Accept": "application/json", **(headers or {})}
    data = None
    if body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=20) as r:
        return json.load(r)

def _part(mpn, maker="", description="", stock=None, price=None, url="", datasheet="", params=None, sku=""):
    return {"mpn": mpn or "", "maker": maker, "description": description, "stock": stock, "price": price,
            "url": url, "datasheet": datasheet, "params": params or {}, "sku": sku}

def lcsc(query):  # jlcsearch community service: basic fields only
    return [_part(p["mpn"], stock=p["stock"], price=p["price"], sku=p["lcsc"],
                  url=f"https://www.lcsc.com/product-detail/{p['lcsc']}.html",
                  params={"Package": p["package"], "JLC basic part": "yes" if p["basic"] else "no"})
            for p in core.search_lcsc(query)[:10]]

_token = {"value": "", "expires": 0}

def digikey(query):
    cid = os.environ["DIGIKEY_CLIENT_ID"]
    if time.time() >= _token["expires"]:
        t = _get("https://api.digikey.com/v1/oauth2/token", form={
            "client_id": cid, "client_secret": os.environ["DIGIKEY_CLIENT_SECRET"],
            "grant_type": "client_credentials"})
        _token.update(value=t["access_token"], expires=time.time() + int(t["expires_in"]) - 60)
    r = _get("https://api.digikey.com/products/v4/search/keyword", {"Keywords": query, "Limit": 10}, {
        "Authorization": f"Bearer {_token['value']}", "X-DIGIKEY-Client-Id": cid,
        "X-DIGIKEY-Locale-Site": os.environ.get("DIGIKEY_SITE", "NZ"),
        "X-DIGIKEY-Locale-Currency": os.environ.get("DIGIKEY_CURRENCY", "NZD"),
        "X-DIGIKEY-Locale-Language": "en"})
    return [_part(p.get("ManufacturerProductNumber"), (p.get("Manufacturer") or {}).get("Name", ""),
                  (p.get("Description") or {}).get("ProductDescription", ""), p.get("QuantityAvailable"),
                  p.get("UnitPrice"), p.get("ProductUrl", ""), p.get("DatasheetUrl", ""),
                  {x.get("ParameterText"): x.get("ValueText") for x in p.get("Parameters") or []})
            for p in (r.get("ExactMatches") or []) + (r.get("Products") or [])]

def mouser(query):
    r = _get("https://api.mouser.com/api/v1/search/keyword?" +
             urllib.parse.urlencode({"apiKey": os.environ["MOUSER_API_KEY"]}),
             {"SearchByKeywordRequest": {"keyword": query, "records": 10, "startingRecord": 0}})
    if r.get("Errors"):
        raise RuntimeError(f"Mouser: {r['Errors'][0].get('Message')}")
    return [_part(p.get("ManufacturerPartNumber"), p.get("Manufacturer", ""), p.get("Description", ""),
                  p.get("AvailabilityInStock"), ((p.get("PriceBreaks") or [{}])[0]).get("Price"),
                  p.get("ProductDetailUrl", ""), p.get("DataSheetUrl", ""),
                  {a.get("AttributeName"): a.get("AttributeValue") for a in p.get("ProductAttributes") or []},
                  p.get("MouserPartNumber", ""))
            for p in (r.get("SearchResults") or {}).get("Parts", [])]

def element14(query):
    r = _get("https://api.element14.com/catalog/products?" + urllib.parse.urlencode({
        "term": f"any:{query}", "storeInfo.id": os.environ.get("ELEMENT14_STORE", "nz.element14.com"),
        "resultsSettings.offset": 0, "resultsSettings.numberOfResults": 10,
        "resultsSettings.responseGroup": "large", "callInfo.responseDataFormat": "json",
        "callInfo.apiKey": os.environ["ELEMENT14_API_KEY"]}))
    out = []
    for p in (r.get("keywordSearchReturn") or {}).get("products", []):
        stock = p.get("stock")
        out.append(_part(
            p.get("translatedManufacturerPartNumber") or (p.get("manufacturerPartNumberList") or [""])[0],
            p.get("brandName") or p.get("vendorName", ""), p.get("displayName", ""),
            stock.get("level") if isinstance(stock, dict) else stock,
            ((p.get("prices") or [{}])[0]).get("cost"), p.get("productURL") or p.get("productDetailUrl", ""),
            ((p.get("datasheets") or [{}])[0]).get("url", ""),
            {a.get("attributeLabel"): f"{a.get('attributeValue', '')} {a.get('attributeUnit', '')}".strip()
             for a in p.get("attributes") or []}, p.get("sku", "")))
    return out

SUPPLIERS = {"LCSC": (lcsc, []), "DigiKey": (digikey, ["DIGIKEY_CLIENT_ID", "DIGIKEY_CLIENT_SECRET"]),
             "Mouser": (mouser, ["MOUSER_API_KEY"]), "element14": (element14, ["ELEMENT14_API_KEY"])}

def configured():
    return {name: all(os.environ.get(k) for k in keys) for name, (_, keys) in SUPPLIERS.items()}

def search(name, query):
    if not configured().get(name):
        raise ValueError(f"{name} is not set up. Set its API key and restart the app.")
    return SUPPLIERS[name][0](query)