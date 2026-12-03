"""Offline geocoding (tiny built-in gazetteer) + haversine road-distance estimate."""
import math
import re

# name, state, lat, lng  (approximate city centers; prototype only)
_CITIES = """
Denver,CO,39.7392,-104.9903
Aurora,CO,39.7294,-104.8319
Colorado Springs,CO,38.8339,-104.8214
Falcon,CO,38.9311,-104.6247
Peyton,CO,39.0336,-104.5144
Pueblo,CO,38.2544,-104.6091
Fort Collins,CO,40.5853,-105.0844
Greeley,CO,40.4233,-104.7091
Boulder,CO,40.0150,-105.2705
Brighton,CO,39.9853,-104.8205
Commerce City,CO,39.8083,-104.9339
Limon,CO,39.2639,-103.6922
Fort Morgan,CO,40.2503,-103.7997
Grand Junction,CO,39.0639,-108.5506
Trinidad,CO,37.1695,-104.5008
Cheyenne,WY,41.1400,-104.8202
Casper,WY,42.8666,-106.3131
Billings,MT,45.7833,-108.5007
Salt Lake City,UT,40.7608,-111.8910
Albuquerque,NM,35.0844,-106.6504
Santa Fe,NM,35.6870,-105.9378
Amarillo,TX,35.2220,-101.8313
Lubbock,TX,33.5779,-101.8552
Midland,TX,31.9973,-102.0779
Odessa,TX,31.8457,-102.3676
Dallas,TX,32.7767,-96.7970
Fort Worth,TX,32.7555,-97.3308
Houston,TX,29.7604,-95.3698
San Antonio,TX,29.4241,-98.4936
Austin,TX,30.2672,-97.7431
Oklahoma City,OK,35.4676,-97.5164
Tulsa,OK,36.1540,-95.9928
Wichita,KS,37.6872,-97.3301
Goodland,KS,39.3508,-101.7127
Hays,KS,38.8792,-99.3268
Dodge City,KS,37.7528,-100.0171
Garden City,KS,37.9717,-100.8727
Kansas City,MO,39.0997,-94.5786
Omaha,NE,41.2565,-95.9345
Des Moines,IA,41.5868,-93.6250
St. Louis,MO,38.6270,-90.1994
Chicago,IL,41.8781,-87.6298
Memphis,TN,35.1495,-90.0490
Nashville,TN,36.1627,-86.7816
Chattanooga,TN,35.0456,-85.3097
Louisville,KY,38.2527,-85.7585
Indianapolis,IN,39.7684,-86.1581
Columbus,OH,39.9612,-82.9988
Atlanta,GA,33.7490,-84.3880
Fayetteville,GA,33.4487,-84.4549
Marietta,GA,33.9526,-84.5499
Peachtree City,GA,33.3968,-84.5958
Forest Park,GA,33.6221,-84.3690
Savannah,GA,32.0809,-81.0912
Birmingham,AL,33.5186,-86.8104
Jacksonville,FL,30.3322,-81.6557
Charlotte,NC,35.2271,-80.8431
Phoenix,AZ,33.4484,-112.0740
Las Vegas,NV,36.1699,-115.1398
Los Angeles,CA,34.0522,-118.2437
Boise,ID,43.6150,-116.2023
Williston,ND,48.1470,-103.6180
Minot,ND,48.2330,-101.2923
Bismarck,ND,46.8083,-100.7837
Sioux Falls,SD,43.5446,-96.7311
Rapid City,SD,44.0805,-103.2310
"""

GAZETTEER = {}
for _line in _CITIES.strip().splitlines():
    n, st, la, lo = _line.split(",")
    GAZETTEER[f"{n}, {st}".lower()] = (f"{n}, {st}", float(la), float(lo))


def city_names():
    return sorted(v[0] for v in GAZETTEER.values())


class GeocodeError(ValueError):
    pass


def geocode(text: str):
    """'City, ST' (from the gazetteer), bare 'City', or 'lat,lng'. Returns (label, lat, lng)."""
    t = (text or "").strip()
    if not t:
        raise GeocodeError("Location is required")
    m = re.fullmatch(r"\s*(-?\d{1,2}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*", t)
    if m:
        la, lo = float(m.group(1)), float(m.group(2))
        if not (-90 <= la <= 90 and -180 <= lo <= 180):
            raise GeocodeError(f"Bad coordinates: {t}")
        return (f"{la:.4f}, {lo:.4f}", la, lo)
    key = re.sub(r"\s+", " ", t).lower()
    if key in GAZETTEER:
        return GAZETTEER[key]
    matches = [v for k, v in GAZETTEER.items() if k.split(",")[0] == key]
    if len(matches) == 1:
        return matches[0]
    raise GeocodeError(f"Unknown location '{t}'. Pick a 'City, ST' from the list or enter 'lat,lng'.")


def haversine_miles(lat1, lng1, lat2, lng2) -> float:
    r = 3958.7613
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def road_miles(lat1, lng1, lat2, lng2, road_factor=1.2) -> float:
    return round(haversine_miles(lat1, lng1, lat2, lng2) * road_factor, 1)
