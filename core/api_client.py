import math
import re
import time
import xml.etree.ElementTree as ET
import concurrent.futures
from datetime import datetime
from io import BytesIO
import requests
from urllib3.util.retry import Retry
from PIL import Image, ImageOps

HEADERS_BROWSER = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

HTTP_SESSION = requests.Session()
HTTP_SESSION.headers.update(HEADERS_BROWSER)
_retry_cfg = Retry(
    total=2,
    backoff_factor=0.4,
    status_forcelist=[502, 503, 504],
    allowed_methods=["GET"],
)
_adapter = requests.adapters.HTTPAdapter(
    max_retries=_retry_cfg,
    pool_connections=25,
    pool_maxsize=25,
)
HTTP_SESSION.mount("https://", _adapter)
HTTP_SESSION.mount("http://", _adapter)


def resolver_steam_id(input_usuario):
    limpio = (input_usuario or "").strip().rstrip("/")
    if not limpio:
        return None
    if "steamcommunity.com" in limpio:
        partes = [p for p in limpio.split("/") if p]
        if "profiles" in partes:
            idx = partes.index("profiles")
            if idx + 1 < len(partes):
                return partes[idx + 1]
        if "id" in partes:
            idx = partes.index("id")
            if idx + 1 < len(partes):
                limpio = partes[idx + 1]
    if re.match(r"^\d{17}$", limpio):
        return limpio
    try:
        url_xml = f"https://steamcommunity.com/id/{limpio}/?xml=1"
        resp = HTTP_SESSION.get(url_xml, timeout=5)
        if resp.status_code == 200:
            root = ET.fromstring(resp.content)
            steam_id_elem = root.find("steamID64")
            if steam_id_elem is not None and steam_id_elem.text:
                return steam_id_elem.text
    except Exception:
        pass
    return limpio


def _parse_positive_float(val, min_val=50.0, max_val=100000.0):
    """Valida que un valor numérico sea finito, positivo y dentro del rango razonable de ARS/USD."""
    if val is None or isinstance(val, (bool, dict, list)):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0 or num < min_val or num > max_val:
        return None
    return num


def _extract_criptoya_oficial(data):
    raw_of = data.get("oficial") if isinstance(data, dict) else None
    if isinstance(raw_of, dict):
        for k in ("price", "ask", "venta"):
            parsed = _parse_positive_float(raw_of.get(k))
            if parsed is not None:
                return parsed
        return None
    return _parse_positive_float(raw_of)


def obtener_cotizaciones_dolar(session=None):
    """Consulta oficial, cripto, MEP y tarjeta en 1 petición principal con 2 fallbacks resilientes."""
    sess = session or HTTP_SESSION
    oficial = None
    cripto = None
    mep = None
    tarjeta = None
    sources = []

    # 1. Principal: DolarAPI unificado (1 sola petición para todas las cotizaciones)
    try:
        r = sess.get("https://dolarapi.com/v1/dolares", timeout=4)
        if r.status_code == 200:
            items = r.json()
            if isinstance(items, list):
                got_dolarapi = False
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    casa = str(item.get("casa") or "").lower()
                    venta = _parse_positive_float(item.get("venta"))
                    if venta is None:
                        continue
                    if casa == "oficial" and oficial is None:
                        oficial = venta
                        got_dolarapi = True
                    elif casa == "cripto" and cripto is None:
                        cripto = venta
                        got_dolarapi = True
                    elif casa == "bolsa" and mep is None:
                        mep = venta
                        got_dolarapi = True
                    elif casa == "tarjeta" and tarjeta is None:
                        tarjeta = venta
                        got_dolarapi = True
                if got_dolarapi:
                    sources.append("DolarAPI")
    except Exception:
        pass

    # 2. Fallback 1: CriptoYa (si falta oficial o cripto)
    if oficial is None or cripto is None:
        try:
            r2 = sess.get("https://criptoya.com/api/dolar", timeout=4)
            if r2.status_code == 200:
                data = r2.json()
                if isinstance(data, dict):
                    got_criptoya = False
                    if oficial is None:
                        parsed_of = _extract_criptoya_oficial(data)
                        if parsed_of is not None:
                            oficial = parsed_of
                            got_criptoya = True
                    if cripto is None:
                        cr_node = data.get("cripto")
                        cr_val = None
                        if isinstance(cr_node, dict):
                            usdt = cr_node.get("usdt")
                            if isinstance(usdt, dict):
                                cr_val = usdt.get("ask") or usdt.get("price")
                            if cr_val is None:
                                cr_val = cr_node.get("price")
                        parsed_cr = _parse_positive_float(cr_val)
                        if parsed_cr is not None:
                            cripto = parsed_cr
                            got_criptoya = True
                    if mep is None:
                        mep_node = data.get("mep")
                        mep_val = None
                        if isinstance(mep_node, dict):
                            al30 = mep_node.get("al30")
                            if isinstance(al30, dict) and isinstance(al30.get("ci"), dict):
                                mep_val = al30["ci"].get("price")
                            if mep_val is None:
                                mep_val = mep_node.get("price")
                        parsed_mep = _parse_positive_float(mep_val)
                        if parsed_mep is not None:
                            mep = parsed_mep
                            got_criptoya = True
                    if got_criptoya:
                        sources.append("CriptoYa")
        except Exception:
            pass

    # 3. Fallback 2: Bluelytics (si aún falta oficial)
    if oficial is None:
        try:
            r3 = sess.get("https://api.bluelytics.com.ar/v2/latest", timeout=4)
            if r3.status_code == 200:
                data3 = r3.json()
                if isinstance(data3, dict) and isinstance(data3.get("oficial"), dict):
                    parsed_bl = _parse_positive_float(data3["oficial"].get("value_sell"))
                    if parsed_bl is not None:
                        oficial = parsed_bl
                        sources.append("Bluelytics")
        except Exception:
            pass

    return {
        "ok": any(v is not None for v in (oficial, cripto, mep)),
        "oficial": oficial,
        "cripto": cripto,
        "mep": mep,
        "tarjeta": tarjeta,
        "source": " + ".join(sources) if sources else "",
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }


def consultar_dolar_api(tipo="oficial"):
    try:
        r = HTTP_SESSION.get(f"https://dolarapi.com/v1/dolares/{tipo}", timeout=4)
        if r.status_code == 200:
            parsed = _parse_positive_float((r.json() or {}).get("venta"))
            if parsed is not None:
                return parsed
    except Exception:
        pass

    try:
        r2 = HTTP_SESSION.get("https://criptoya.com/api/dolar", timeout=4)
        if r2.status_code == 200:
            data = r2.json() or {}
            if tipo == "cripto":
                val = _parse_positive_float(data.get("cripto", {}).get("usdt", {}).get("ask"))
                if val is not None:
                    return val
            if tipo == "oficial":
                val = _extract_criptoya_oficial(data)
                if val is not None:
                    return val
    except Exception:
        pass

    return None


class SteamAPIClient:
    """
    Cliente de red unificado bajo estrategia Zero-Waste (SRP / DIP):
    - Agrupa consultas a Steam Store en lotes (batching) para precios y metadatos básicos.
    - Paraleliza la descarga de la Ficha Técnica (5 endpoints simultáneos en < 700ms).
    """
    def __init__(self, session=None):
        self.session = session or HTTP_SESSION

    def obtener_precios_argentina_lote(self, lista_appids):
        """Consulta precios de hasta N juegos agrupándolos en bloques de 200 AppIDs con fallback y reintento ante HTTP 429."""
        precios_ar = {}
        if not lista_appids:
            return precios_ar
        chunks = [lista_appids[i:i + 200] for i in range(0, len(lista_appids), 200)]

        def _fetch_chunk(chunk):
            ids_str = ",".join(str(x) for x in chunk)
            url = f"https://store.steampowered.com/api/appdetails?appids={ids_str}&cc=ar&filters=price_overview"
            for attempt in range(2):
                try:
                    r = self.session.get(url, timeout=8)
                    if r.status_code == 200:
                        data = r.json()
                        if isinstance(data, dict):
                            return data
                    if r.status_code in (414, 500) and len(chunk) > 50:
                        merged = {}
                        for i in range(0, len(chunk), 50):
                            merged.update(_fetch_chunk(chunk[i:i + 50]))
                        return merged
                    if r.status_code == 429 and attempt == 0:
                        time.sleep(1.2)
                        continue
                    if attempt == 0 and r.status_code >= 500:
                        time.sleep(0.8)
                        continue
                    return {}
                except Exception:
                    if attempt == 0:
                        time.sleep(0.8)
                        continue
                    return {}
            return {}

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            for res in ex.map(_fetch_chunk, chunks):
                if isinstance(res, dict):
                    for aid, info in res.items():
                        if not isinstance(info, dict):
                            continue
                        if info.get("success"):
                            data = info.get("data")
                            if isinstance(data, dict) and "price_overview" in data:
                                po = data["price_overview"]
                                precios_ar[str(aid)] = {
                                    "normal": po.get("initial", 0) / 100.0,
                                    "oferta": po.get("final", 0) / 100.0,
                                    "descuento": po.get("discount_percent", 0),
                                }
                            else:
                                # Juegos F2P/gratis: Steam PHP devuelve data=[] o dict sin price_overview
                                precios_ar[str(aid)] = {
                                    "normal": 0.0,
                                    "oferta": 0.0,
                                    "descuento": 0,
                                }
                        elif info.get("success") is False:
                            # Steam respondió OK al lote pero el AppID ya no está listado en la tienda
                            precios_ar[str(aid)] = {
                                "normal": 0.0,
                                "oferta": 0.0,
                                "descuento": 0,
                            }
        return precios_ar

    def resolver_nombre_individual(self, appid):
        """Resuelve el nombre real de un AppID vía Steam appdetails o CheapShark fallback."""
        aid_str = str(appid)
        try:
            url = f"https://store.steampowered.com/api/appdetails?appids={aid_str}&l=spanish&filters=basic"
            r = self.session.get(url, timeout=5)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get(aid_str, {}).get("success"):
                    nm = data[aid_str].get("data", {}).get("name")
                    if nm:
                        return nm.strip()
        except Exception:
            pass
        # Fallback CheapShark
        try:
            url_cs = f"https://www.cheapshark.com/api/1.0/games?steamAppID={aid_str}"
            r_cs = self.session.get(url_cs, timeout=4)
            if r_cs.status_code == 200:
                d_cs = r_cs.json()
                if isinstance(d_cs, list) and d_cs and d_cs[0].get("external"):
                    return d_cs[0]["external"].strip()
        except Exception:
            pass
        return None

    def obtener_datos_basicos_lote(self, lista_appids):
        """
        Obtiene nombre ('name') y tipo ('type': game/dlc) de una lista de AppIDs
        usando un pool concurrente de hilos con fallback resiliente.
        """
        basicos = {}
        if not lista_appids:
            return basicos

        def _fetch_uno(aid):
            aid_str = str(aid)
            # Primero intento Steam appdetails
            try:
                url = f"https://store.steampowered.com/api/appdetails?appids={aid_str}&l=spanish&filters=basic"
                r = self.session.get(url, timeout=5)
                if r.status_code == 200:
                    data = r.json()
                    if isinstance(data, dict) and data.get(aid_str, {}).get("success"):
                        d_inner = data[aid_str].get("data", {})
                        if isinstance(d_inner, dict) and d_inner.get("name"):
                            return aid_str, {
                                "name": d_inner.get("name").strip(),
                                "type": d_inner.get("type", "game"),
                                "header_image": d_inner.get("header_image")
                            }
            except Exception:
                pass

            # Fallback CheapShark para garantizar el nombre oficial
            try:
                url_cs = f"https://www.cheapshark.com/api/1.0/games?steamAppID={aid_str}"
                r_cs = self.session.get(url_cs, timeout=4)
                if r_cs.status_code == 200:
                    d_cs = r_cs.json()
                    if isinstance(d_cs, list) and d_cs and d_cs[0].get("external"):
                        return aid_str, {
                            "name": d_cs[0]["external"].strip(),
                            "type": "game",
                            "header_image": None
                        }
            except Exception:
                pass

            return aid_str, None

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            resultados = ex.map(_fetch_uno, lista_appids)
            for aid_str, res in resultados:
                if res:
                    basicos[aid_str] = res
        return basicos

    def obtener_header_image(self, appid):
        """Rescata la URL oficial de header_image desde Steam API (con hash) cuando las URLs estáticas dan 404."""
        if not appid:
            return None
        try:
            url = f"https://store.steampowered.com/api/appdetails?appids={appid}&filters=basic"
            r = self.session.get(url, timeout=3.5)
            if r.status_code == 200:
                info = r.json().get(str(appid), {})
                if isinstance(info, dict) and info.get("success"):
                    return info.get("data", {}).get("header_image")
        except Exception:
            pass
        return None

    def obtener_historial_global_cheapshark(self, appid, db_manager=None):
        """
        Consulta en CheapShark el récord histórico real de todos los tiempos (cheapestPrice / cheapestPriceEver)
        y el precio minorista normal (retailPrice) del juego en Steam.
        Prioriza el endpoint `/deals?storeID=1&steamAppID=` + `/deals?id=` (evita rate-limits 429 de `/games`),
        con fallback a `/games?steamAppID=`.
        Si se provee db_manager, registra ese récord real con su fecha exacta en SQLite.
        """
        if not appid:
            return None
        appid_str = str(appid)

        def _procesar_y_guardar(p_val, ts, retail_price):
            dt_obj = datetime.fromtimestamp(ts) if ts > 0 else datetime.now()
            fecha_iso = dt_obj.strftime("%Y-%m-%d")
            fecha_display = dt_obj.strftime("%d/%m/%Y")
            if db_manager and p_val > 0:
                db_manager.registrar_punto_historico_externo(appid_str, p_val, fecha_iso)
            return {
                "atl_price": p_val,
                "atl_date_iso": fecha_iso,
                "atl_date_display": fecha_display,
                "retail_price": retail_price
            }

        # 1. Vía principal sin bloqueo 429: /deals?storeID=1&steamAppID=... -> /deals?id=...
        try:
            r_deals = self.session.get(
                f"https://www.cheapshark.com/api/1.0/deals?storeID=1&steamAppID={appid_str}",
                timeout=4.5
            )
            if r_deals.status_code == 200 and r_deals.json():
                d0 = r_deals.json()[0]
                deal_id = d0.get("dealID")
                retail_p = float(d0.get("normalPrice") or 0.0)
                if deal_id:
                    r_dinfo = self.session.get(
                        f"https://www.cheapshark.com/api/1.0/deals?id={deal_id}",
                        timeout=4.5
                    )
                    if r_dinfo.status_code == 200:
                        d_json = r_dinfo.json()
                        g_info = d_json.get("gameInfo", {})
                        if g_info.get("retailPrice"):
                            retail_p = float(g_info["retailPrice"])
                        cheapest = d_json.get("cheapestPrice", {})
                        if cheapest.get("price"):
                            return _procesar_y_guardar(
                                float(cheapest["price"]),
                                int(cheapest.get("date", 0)),
                                retail_p
                            )
        except Exception:
            pass

        # 2. Fallback clásico: /games?steamAppID=...
        try:
            r_cs = self.session.get(f"https://www.cheapshark.com/api/1.0/games?steamAppID={appid_str}", timeout=4)
            if r_cs.status_code == 200 and r_cs.json():
                g_id = r_cs.json()[0].get("gameID")
                if g_id:
                    r_det = self.session.get(f"https://www.cheapshark.com/api/1.0/games?id={g_id}", timeout=4)
                    if r_det.status_code == 200:
                        det_json = r_det.json()
                        cheapest = det_json.get("cheapestPriceEver", {})
                        deals = det_json.get("deals", [])
                        retail_price = 0.0
                        for d in deals:
                            if str(d.get("storeID")) == "1" and d.get("retailPrice"):
                                retail_price = float(d["retailPrice"])
                                break
                        if not retail_price and deals and deals[0].get("retailPrice"):
                            retail_price = float(deals[0]["retailPrice"])

                        if cheapest.get("price"):
                            return _procesar_y_guardar(
                                float(cheapest["price"]),
                                int(cheapest.get("date", 0)),
                                retail_price
                            )
        except Exception:
            pass
        return None

    def obtener_biblioteca_detalle(self, steam_id_input, api_key=""):
        """
        Descarga la biblioteca de juegos de un usuario de Steam con nombre y horas jugadas.
        Usa la API oficial IPlayerService/GetOwnedGames si hay api_key, o el XML público como respaldo.
        Retorna (steam_id_resuelto, lista_dicts_juegos).
        """
        steam_id = resolver_steam_id(steam_id_input)
        if not steam_id:
            return None, []

        juegos = []
        if api_key:
            try:
                url = (
                    "https://api.steampowered.com/IPlayerService/GetOwnedGames/v0001/"
                    f"?key={api_key}&steamid={steam_id}&include_appinfo=1&include_played_free_games=1&format=json"
                )
                r = self.session.get(url, timeout=8)
                if r.status_code == 200:
                    games_raw = r.json().get("response", {}).get("games", [])
                    for g in games_raw:
                        aid = str(g.get("appid", ""))
                        if not aid:
                            continue
                        mins = int(g.get("playtime_forever", 0))
                        juegos.append({
                            "appid": aid,
                            "titulo": g.get("name") or f"App {aid}",
                            "horas": round(mins / 60.0, 1),
                            "minutos": mins,
                            "thumb_url": f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{aid}/capsule_sm_120.jpg"
                        })
            except Exception:
                pass

        if not juegos:
            try:
                url_xml = f"https://steamcommunity.com/profiles/{steam_id}/games?tab=all&xml=1"
                r_xml = self.session.get(url_xml, timeout=8)
                if r_xml.status_code == 200 and r_xml.text.lstrip().startswith("<?xml"):
                    root = ET.fromstring(r_xml.content)
                    for game_elem in root.findall(".//game"):
                        aid_el = game_elem.find("appID")
                        name_el = game_elem.find("name")
                        hrs_el = game_elem.find("hoursOnRecord")
                        if aid_el is not None and aid_el.text:
                            aid = aid_el.text.strip()
                            nombre = name_el.text.strip() if (name_el is not None and name_el.text) else f"App {aid}"
                            hrs_txt = hrs_el.text.strip().replace(",", "") if (hrs_el is not None and hrs_el.text) else "0"
                            try:
                                hrs_val = float(hrs_txt)
                            except Exception:
                                hrs_val = 0.0
                            juegos.append({
                                "appid": aid,
                                "titulo": nombre,
                                "horas": round(hrs_val, 1),
                                "minutos": int(hrs_val * 60),
                                "thumb_url": f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{aid}/capsule_sm_120.jpg"
                            })
            except Exception:
                pass

        # 3. Respaldo final: Perfil público XML (<mostPlayedGames>) cuando Steam pide login/API Key para el listado completo
        if not juegos:
            try:
                url_prof = f"https://steamcommunity.com/profiles/{steam_id}/?xml=1"
                r_prof = self.session.get(url_prof, timeout=8)
                if r_prof.status_code == 200 and r_prof.text.lstrip().startswith("<?xml"):
                    root_p = ET.fromstring(r_prof.content)
                    for mg in root_p.findall(".//mostPlayedGame"):
                        link_el = mg.find("gameLink")
                        name_el = mg.find("gameName")
                        hrs_el = mg.find("hoursOnRecord")
                        if link_el is not None and link_el.text:
                            m_aid = re.search(r"/app/(\d+)", link_el.text)
                            if m_aid:
                                aid = m_aid.group(1)
                                nombre = name_el.text.strip() if (name_el is not None and name_el.text) else f"App {aid}"
                                hrs_txt = hrs_el.text.strip().replace(",", "") if (hrs_el is not None and hrs_el.text) else "0"
                                try:
                                    hrs_val = float(hrs_txt)
                                except Exception:
                                    hrs_val = 0.0
                                juegos.append({
                                    "appid": aid,
                                    "titulo": nombre,
                                    "horas": round(hrs_val, 1),
                                    "minutos": int(hrs_val * 60),
                                    "thumb_url": f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{aid}/capsule_sm_120.jpg"
                                })
            except Exception:
                pass

        juegos.sort(key=lambda x: x["horas"], reverse=True)
        return steam_id, juegos

    def descargar_ficha_completa_paralelo(self, appid, db_manager=None):
        """
        Descarga simultáneamente los recursos de la Ficha Técnica usando un pool de hilos
        (incluyendo comparativa de Precio Regional LATAM-USD vs US y capturas de pantalla).
        Retorna (data, poster_pil, review_summary, historico_global, proton_tier).
        """
        appid = str(appid)

        def _fetch_steam_details():
            try:
                r = self.session.get(f"https://store.steampowered.com/api/appdetails?appids={appid}&cc=ar&l=spanish", timeout=6)
                if r.status_code == 200:
                    raw = r.json().get(appid, {})
                    if raw.get("success"):
                        return raw.get("data", {})
            except Exception:
                pass
            return None

        def _fetch_us_price():
            try:
                r_us = self.session.get(f"https://store.steampowered.com/api/appdetails?appids={appid}&cc=us&filters=price_overview", timeout=4)
                if r_us.status_code == 200:
                    raw_us = r_us.json().get(appid, {})
                    if isinstance(raw_us, dict) and raw_us.get("success"):
                        po_us = raw_us.get("data", {}).get("price_overview", {})
                        if po_us:
                            return {
                                "normal_us": po_us.get("initial", 0) / 100.0,
                                "final_us": po_us.get("final", 0) / 100.0
                            }
            except Exception:
                pass
            return None

        def _fetch_reviews():
            try:
                r_rev = self.session.get(
                    f"https://store.steampowered.com/appreviews/{appid}?json=1&language=all&purchase_type=all&num_per_page=0",
                    timeout=4,
                )
                ctype = (r_rev.headers.get("content-type") or "").lower()
                if r_rev.status_code == 200 and "json" in ctype:
                    q_sum = r_rev.json().get("query_summary", {})
                    desc_rev = q_sum.get("review_score_desc", "")
                    tot_rev = int(q_sum.get("total_reviews", 0) or 0)
                    traducciones = {
                        "Overwhelmingly Positive": "extremadamente positivas",
                        "Very Positive": "muy positivas",
                        "Positive": "positivas",
                        "Mostly Positive": "mayormente positivas",
                        "Mixed": "variadas",
                        "Mostly Negative": "mayormente negativas",
                        "Negative": "negativas",
                    }
                    desc_es = traducciones.get(desc_rev, desc_rev.lower())
                    if tot_rev > 0 and desc_es:
                        return (desc_es, f"({tot_rev:,} reseñas)".replace(",", "."))
            except Exception:
                pass
            # Fallback a SteamSpy si Steam devuelve HTML/captcha o rate-limit
            try:
                r_spy = self.session.get(
                    f"https://steamspy.com/api.php?request=appdetails&appid={appid}",
                    timeout=3.5,
                )
                if r_spy.status_code == 200:
                    s_data = r_spy.json()
                    if isinstance(s_data, dict):
                        pos = int(s_data.get("positive", 0) or 0)
                        neg = int(s_data.get("negative", 0) or 0)
                        tot_rev = pos + neg
                        if tot_rev > 0:
                            pct = (pos / tot_rev) * 100.0
                            if pct >= 95.0 and tot_rev >= 500:
                                desc_es = "extremadamente positivas"
                            elif pct >= 80.0:
                                desc_es = "muy positivas"
                            elif pct >= 70.0:
                                desc_es = "mayormente positivas"
                            elif pct >= 40.0:
                                desc_es = "variadas"
                            elif pct >= 20.0:
                                desc_es = "mayormente negativas"
                            else:
                                desc_es = "negativas"
                            return (desc_es, f"({tot_rev:,} reseñas)".replace(",", "."))
            except Exception:
                pass
            return None

        def _fetch_cheapshark_atl():
            res_atl = self.obtener_historial_global_cheapshark(appid, db_manager=db_manager)
            if res_atl:
                return (res_atl["atl_price"], res_atl["atl_date_display"])
            return None

        def _fetch_protondb():
            try:
                r_pdb = self.session.get(f"https://www.protondb.com/api/v1/reports/summaries/{appid}.json", timeout=4)
                if r_pdb.status_code == 200:
                    tier = r_pdb.json().get("tier")
                    if tier:
                        return tier.capitalize()
            except Exception:
                pass
            return None

        def _fetch_poster():
            urls_poster = [
                f"https://cdn.akamai.steamstatic.com/steam/apps/{appid}/library_600x900.jpg",
                f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{appid}/library_600x900.jpg",
                f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/library_600x900.jpg",
                f"https://cdn.akamai.steamstatic.com/steam/apps/{appid}/header.jpg",
                f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{appid}/header.jpg"
            ]
            for u in urls_poster:
                try:
                    rp = self.session.get(u, timeout=4)
                    if rp.status_code == 200 and len(rp.content) > 800:
                        img_raw = Image.open(BytesIO(rp.content))
                        img_raw.load()
                        return ImageOps.fit(img_raw, (200, 300), Image.Resampling.LANCZOS)
                except Exception:
                    continue
            return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            f_data = ex.submit(_fetch_steam_details)
            f_us = ex.submit(_fetch_us_price)
            f_rev = ex.submit(_fetch_reviews)
            f_atl = ex.submit(_fetch_cheapshark_atl)
            f_pdb = ex.submit(_fetch_protondb)
            f_pos = ex.submit(_fetch_poster)

            data = f_data.result()
            us_price_info = f_us.result()
            review_summary = f_rev.result()
            historico_global = f_atl.result()
            proton_tier = f_pdb.result()
            poster_pil = f_pos.result()

        if isinstance(data, dict) and us_price_info:
            data["_us_price_info"] = us_price_info

        if poster_pil is None and isinstance(data, dict) and data.get("header_image"):
            try:
                rp = self.session.get(data["header_image"], timeout=4)
                if rp.status_code == 200 and len(rp.content) > 800:
                    img_raw = Image.open(BytesIO(rp.content))
                    img_raw.load()
                    poster_pil = ImageOps.fit(img_raw, (200, 300), Image.Resampling.LANCZOS)
            except Exception:
                pass

        return data, poster_pil, review_summary, historico_global, proton_tier
