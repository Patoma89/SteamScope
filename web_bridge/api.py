"""
Puente Backend JSON puro para SteamScope 3.0 NEXT (Edge WebView2 + pywebview).
Consume exclusivamente la capa core/ sin importar Tkinter, CustomTkinter ni pywebview.
"""
import ctypes
import hashlib
import os
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from core.api_client import HTTP_SESSION, SteamAPIClient
from core.config import (
    APP_NAME,
    APP_VERSION,
    FALLBACK_RELEASES_WEB,
    GITHUB_API_RELEASES,
    PATCH_NOTES,
    SKIN_PALETTES,
    STEAM_CALENDAR,
    UPDATE_JSON_URL,
    ConfigManager,
    SoundManager,
)
from core.database import DatabaseManager
from core.filters import normalizar_texto
from core.pricing import _parse_version_tuple
from web_bridge.api_account import WebAPIAccountMixin
from web_bridge.api_deals import WebAPIDealsMixin
from web_bridge.api_ficha import WebAPIFichaMixin
from web_bridge.api_tools import WebAPIToolsMixin

VALID_CURRENCIES = ("USD", "ARS (Tarjeta)", "ARS (Cripto)")

_QUICK_NAVIGATION_ITEMS = [
    {"id": "command_center", "title": "Centro de Mando", "subtitle": "Vista general, métricas y accesos rápidos", "tab": "command_center"},
    {"id": "deals", "title": "Ofertas y Búsqueda", "subtitle": "Explorar descuentos de Steam con precios ARS/USD", "tab": "deals"},
    {"id": "radar", "title": "Radar Epic & GOG", "subtitle": "Juegos 100% gratis semanales y promociones", "tab": "radar"},
    {"id": "atl", "title": "Mínimos Históricos (ATL)", "subtitle": "Historial de mínimos históricos (All-Time Low) detectados", "tab": "atl"},
    {"id": "watchlist", "title": "Mi Watchlist", "subtitle": "Seguimiento de precios objetivo y rebajas", "tab": "watchlist"},
    {"id": "library", "title": "Mi Biblioteca & Co-op", "subtitle": "Caché SQLite, valuador de cuenta y cruce Co-op", "tab": "library"},
    {"id": "cards", "title": "Gestor de Cromos", "subtitle": "Valorización de inventario y saldo financiable", "tab": "cards"},
    {"id": "dashboard", "title": "Dashboard Visual", "subtitle": "Gráficos de descuentos, géneros y backlog", "tab": "dashboard"},
    {"id": "versus", "title": "Comparador Versus", "subtitle": "Comparativa cara a cara entre dos juegos", "tab": "versus"},
    {"id": "roulette", "title": "Ruleta Loot Box", "subtitle": "Sorteo sorpresa de ofertas o backlog", "tab": "roulette"},
    {"id": "events", "title": "Eventos & Calc", "subtitle": "Calendario oficial de Steam Sales y calculadora ARS", "tab": "events"},
    {"id": "settings", "title": "Ajustes", "subtitle": "Steam ID, API Key, Dólar, Webhook y Backup", "tab": "settings"},
]


def _normalize_moneda(moneda_raw: Any) -> str:
    txt = str(moneda_raw or "USD")
    if "Cripto" in txt or "🪙" in txt:
        return "ARS (Cripto)"
    if "ARS" in txt or "Tarjeta" in txt or "💳" in txt:
        return "ARS (Tarjeta)"
    return "USD"


def _normalize_sha256(raw: Any) -> str:
    """Normaliza un digest SHA-256 (acepta prefijo 'sha256:') devolviendo 64 chars hex o cadena vacía."""
    txt = str(raw or "").strip().lower()
    if txt.startswith("sha256:"):
        txt = txt[7:].strip()
    if len(txt) == 64 and all(ch in "0123456789abcdef" for ch in txt):
        return txt
    return ""


class SteamScopeWebAPI(WebAPIDealsMixin, WebAPIFichaMixin, WebAPIAccountMixin, WebAPIToolsMixin):
    """API JSON-serializable entre `core/` y la interfaz GPU `web_ui/`."""

    def __init__(
        self,
        db: Optional[DatabaseManager] = None,
        config: Optional[ConfigManager] = None,
        sfx: Optional[SoundManager] = None,
        api_client: Optional[SteamAPIClient] = None,
        on_toggle_topmost: Optional[Callable[[bool], None]] = None,
        on_open_url: Optional[Callable[[str], Any]] = None,
        on_save_dialog: Optional[Callable[[str, str], Optional[str]]] = None,
        on_quit: Optional[Callable[[], None]] = None,
        on_update_progress: Optional[Callable[[float, str], None]] = None,
    ) -> None:
        self.db = db if db is not None else DatabaseManager()
        self.config = config if config is not None else ConfigManager()
        self.sfx = sfx if sfx is not None else SoundManager(self.config)
        self.api_client = api_client if api_client is not None else SteamAPIClient()
        self._on_toggle_topmost = on_toggle_topmost
        self._on_open_url = on_open_url
        self._on_save_dialog = on_save_dialog
        self._on_quit = on_quit
        self._on_update_progress = on_update_progress
        self._always_on_top = False
        self._deals_data: List[Dict[str, Any]] = []
        self._watchlist_live_status: Dict[str, Dict[str, Any]] = {}
        self._friend_appids: set = set()
        self._friend_id: str = ""
        self._update_lock = threading.Lock()
        self._update_state: Dict[str, Any] = {
            "running": False,
            "pct": 0.0,
            "status": "",
            "error": "",
            "done": False,
        }

    def _get_fx_values(self) -> Dict[str, Any]:
        d = self.config.datos
        dolar_base = float(d.get("dolar_referencia", 1000.0) or 1000.0)
        dolar_cripto = float(d.get("dolar_cripto_ref", round(dolar_base * 1.15)) or round(dolar_base * 1.15))
        dolar_mep = float(d.get("dolar_mep_ref", dolar_cripto) or dolar_cripto)
        impuestos_pct = float(d.get("impuestos_pct", 51) if d.get("impuestos_pct") is not None else 51)
        moneda = _normalize_moneda(d.get("moneda", "USD"))
        return {
            "dolar_referencia": dolar_base,
            "dolar_cripto_ref": dolar_cripto,
            "dolar_mep_ref": dolar_mep,
            "impuestos_pct": impuestos_pct,
            "moneda": moneda,
            "fx_updated_at": str(d.get("fx_updated_at", "") or ""),
            "fx_updated_ts": float(d.get("fx_updated_ts", 0.0) or 0.0),
            "fx_source": str(d.get("fx_source", "Manual") or "Manual"),
        }

    def get_bootstrap(self) -> Dict[str, Any]:
        """Retorna la configuración inicial completa, skins y métricas del Centro de Mando."""
        d = self.config.datos
        skin_id = str(d.get("tema", "Oscuro"))
        if skin_id not in SKIN_PALETTES:
            skin_id = "Oscuro"

        fx = self._get_fx_values()
        skins_meta = [
            {
                "id": sid,
                "label": sid,
                "mode": pal.get("mode", "Dark"),
                "accent": pal.get("accent", "#38bdf8"),
                "accent_2": pal.get("accent_2", "#1f538d"),
                "bg": pal.get("win_bg", "#242424"),
            }
            for sid, pal in SKIN_PALETTES.items()
        ]

        return {
            "app_name": APP_NAME,
            "app_title": "SteamScope 3.0 NEXT",
            "version": APP_VERSION,
            "skin_id": skin_id,
            "skins": SKIN_PALETTES,
            "skins_meta": skins_meta,
            "moneda": fx["moneda"],
            "vista": str(d.get("vista_resultados", "Normal")),
            "sidebar_collapsed": bool(d.get("sidebar_collapsed", False)),
            "always_on_top": self._always_on_top,
            "dolar_referencia": fx["dolar_referencia"],
            "dolar_cripto_ref": fx["dolar_cripto_ref"],
            "impuestos_pct": fx["impuestos_pct"],
            "presupuesto_carrito_usd": float(d.get("presupuesto_carrito_usd", 0.0) or 0.0),
            "command_center": self.get_command_center_data(),
        }

    def get_command_center_data(self) -> Dict[str, Any]:
        """Construye el payload del Centro de Mando desde SQLite y configuración local."""
        fx = self._get_fx_values()
        dolar_base = fx["dolar_referencia"]
        dolar_cripto = fx["dolar_cripto_ref"]
        mult_tarjeta = 1.0 + (fx["impuestos_pct"] / 100.0)

        atl_count = int(self.db.contar_alertas_atl() or 0)
        raw_atl = self.db.obtener_alertas_atl(limite=8) or []
        recent_atl = [
            {
                "appid": str(a.get("appid", "")),
                "titulo": str(a.get("titulo", "")),
                "precio_usd": float(a.get("precio_usd", 0.0) or 0.0),
                "descuento": int(a.get("desc_pct", 0) or 0),
                "fecha": str(a.get("fecha", "")),
            }
            for a in raw_atl
        ]

        wl_rows = self.db.get_all_watchlist() or []
        target_cnt = sum(1 for r in wl_rows if float(r[6] or 0.0) > 0.0)
        wl_slice = wl_rows[:20]
        wl_covers = self.db.get_cover_urls_batch([r[0] for r in wl_slice]) or {}
        watchlist_preview = [
            {
                "appid": str(r[0]),
                "titulo": str(r[1] or ""),
                "precio_usd": float(r[2] or 0.0),
                "fecha": str(r[3] or ""),
                "link": str(r[4] or f"https://store.steampowered.com/app/{r[0]}"),
                "tag": str(r[5] or ""),
                "target_price": float(r[6] or 0.0),
                "cover_url": wl_covers.get(str(r[0]), ""),
            }
            for r in wl_slice
        ]

        backlog_metrics = self.db.obtener_metricas_backlog() or {}
        library_rows = self.db.get_library_cached() or []
        library_sorted = sorted(library_rows, key=lambda x: float(x.get("horas", 0.0) or 0.0), reverse=True)
        top_slice = library_sorted[:6]
        top_covers = self.db.get_cover_urls_batch([g.get("appid") for g in top_slice]) or {}
        top_games = [
            {
                "appid": str(g.get("appid", "")),
                "titulo": str(g.get("titulo", "")),
                "horas": round(float(g.get("horas", 0.0) or 0.0), 1),
                "price_usd": float(g.get("price_usd", -1.0) if g.get("price_usd") is not None else -1.0),
                "cover_url": top_covers.get(str(g.get("appid", "")), ""),
            }
            for g in top_slice
        ]

        carrito = self.config.datos.get("carrito_guardado", {}) or {}
        items = list(carrito.values())
        tot_usd = sum(float(i.get("precio_oferta_usd", 0.0) or 0.0) for i in items)
        tot_reg = sum(float(i.get("precio_normal_usd", i.get("precio_oferta_usd", 0.0)) or 0.0) for i in items)
        ahorro_usd = max(0.0, tot_reg - tot_usd)
        budget_usd = float(self.config.datos.get("presupuesto_carrito_usd", 0.0) or 0.0)
        budget_pct = round((tot_usd / budget_usd) * 100.0, 1) if budget_usd > 0 else 0.0

        now_utc = datetime.now(timezone.utc)
        next_event = None
        upcoming_candidates = []
        for ev in STEAM_CALENDAR:
            try:
                start_dt = datetime.fromisoformat(ev["start"].replace("Z", "+00:00"))
                end_dt = datetime.fromisoformat(ev["end"].replace("Z", "+00:00"))
            except Exception:
                continue
            if start_dt <= now_utc <= end_dt:
                next_event = {
                    "name": ev["name"],
                    "type": ev.get("type", "Major"),
                    "status": "active",
                    "days_left": max(0, (end_dt - now_utc).days),
                    "start_display": start_dt.strftime("%d/%m/%Y"),
                    "end_display": end_dt.strftime("%d/%m/%Y"),
                }
                break
            if now_utc < start_dt:
                upcoming_candidates.append((start_dt, end_dt, ev))

        if next_event is None and upcoming_candidates:
            upcoming_candidates.sort(key=lambda t: t[0])
            start_dt, end_dt, ev = upcoming_candidates[0]
            next_event = {
                "name": ev["name"],
                "type": ev.get("type", "Major"),
                "status": "upcoming",
                "days_left": max(1, (start_dt - now_utc).days),
                "start_display": start_dt.strftime("%d/%m/%Y"),
                "end_display": end_dt.strftime("%d/%m/%Y"),
            }

        return {
            "atl": {
                "count": atl_count,
                "recent": recent_atl,
            },
            "watchlist": {
                "total": len(wl_rows),
                "with_target": target_cnt,
                "items": watchlist_preview,
            },
            "backlog": {
                "total": int(backlog_metrics.get("total", 0) or 0),
                "sin_jugar": int(backlog_metrics.get("sin_jugar", 0) or 0),
                "apenas_probados": int(backlog_metrics.get("apenas_probados", 0) or 0),
                "viciados": int(backlog_metrics.get("viciados", 0) or 0),
                "horas_totales": float(backlog_metrics.get("horas_totales", 0.0) or 0.0),
                "dinero_sin_estrenar_usd": float(backlog_metrics.get("dinero_sin_estrenar_usd", 0.0) or 0.0),
                "pct_sin_jugar": float(backlog_metrics.get("pct_sin_jugar", 0.0) or 0.0),
                "top_games": top_games,
            },
            "cart": {
                "count": len(items),
                "total_usd": round(tot_usd, 2),
                "total_ars_tarjeta": round(tot_usd * dolar_base * mult_tarjeta),
                "total_ars_cripto": round(tot_usd * dolar_cripto),
                "ahorro_usd": round(ahorro_usd, 2),
                "budget_usd": round(budget_usd, 2),
                "budget_pct": budget_pct,
            },
            "fx": fx,
            "next_event": next_event,
        }

    def set_skin(self, skin_name: str) -> Dict[str, Any]:
        """Aplica y persiste una skin oficial o personalizada."""
        if skin_name not in SKIN_PALETTES:
            return {"ok": False, "error": f"Skin desconocida: {skin_name}"}
        self.config.guardar_basico("tema", skin_name)
        self.sfx.play("click")
        return {"ok": True, "skin_id": skin_name, "palette": SKIN_PALETTES[skin_name]}

    def set_moneda(self, moneda: str) -> Dict[str, Any]:
        """Cambia la moneda activa (USD / ARS Tarjeta / ARS Cripto) y recalcula métricas."""
        if moneda not in VALID_CURRENCIES:
            return {"ok": False, "error": f"Moneda inválida: {moneda}"}
        self.config.guardar_basico("moneda", moneda)
        self.sfx.play("click")
        return {"ok": True, "moneda": moneda, "command_center": self.get_command_center_data()}

    def set_sidebar_collapsed(self, collapsed: bool) -> Dict[str, Any]:
        """Guarda el estado colapsado de la barra lateral."""
        val = bool(collapsed)
        self.config.guardar_basico("sidebar_collapsed", val)
        return {"ok": True, "sidebar_collapsed": val}

    def toggle_always_on_top(self) -> Dict[str, Any]:
        """Alterna la fijación de la ventana sobre otras aplicaciones."""
        self._always_on_top = not self._always_on_top
        if self._on_toggle_topmost is not None:
            self._on_toggle_topmost(self._always_on_top)
        self.sfx.play("click")
        return {"ok": True, "always_on_top": self._always_on_top}

    def global_search(self, query: str) -> Dict[str, Any]:
        """Búsqueda offline instantánea (<5ms) para Spotlight Ctrl+K."""
        q_norm = normalizar_texto(query)
        if len(q_norm) < 2:
            return {"ok": True, "results": []}

        results: List[Dict[str, Any]] = []
        seen_keys = set()

        # 1. Secciones / Acciones rápidas
        for nav in _QUICK_NAVIGATION_ITEMS:
            haystack = normalizar_texto(f"{nav['title']} {nav['subtitle']}")
            if q_norm in haystack:
                results.append({
                    "kind": "Sección",
                    "id": nav["id"],
                    "title": nav["title"],
                    "subtitle": nav["subtitle"],
                    "tab": nav["tab"],
                    "badge": "IR",
                })

        # 2. Watchlist local
        for row in self.db.get_all_watchlist() or []:
            aid = str(row[0])
            titulo = str(row[1] or "")
            tag = str(row[5] or "")
            if q_norm in normalizar_texto(f"{titulo} {tag} {aid}"):
                key = ("wl", aid)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                precio = float(row[2] or 0.0)
                results.append({
                    "kind": "Watchlist",
                    "id": aid,
                    "title": titulo,
                    "subtitle": f"${precio:.2f} USD" + (f" · #{tag}" if tag else ""),
                    "tab": "watchlist",
                    "url": str(row[4] or f"https://store.steampowered.com/app/{aid}"),
                    "badge": f"#{aid}",
                })

        # 3. Biblioteca cacheada en SQLite
        for game in self.db.get_library_cached() or []:
            aid = str(game.get("appid", ""))
            titulo = str(game.get("titulo", ""))
            if q_norm in normalizar_texto(f"{titulo} {aid}"):
                key = ("lib", aid)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                horas = float(game.get("horas", 0.0) or 0.0)
                results.append({
                    "kind": "Biblioteca",
                    "id": aid,
                    "title": titulo,
                    "subtitle": f"{horas:.1f} hs jugadas",
                    "tab": "library",
                    "url": f"https://store.steampowered.com/app/{aid}",
                    "badge": f"{horas:.0f}h",
                })

        # 4. Historial de Récords ATL
        for alert in self.db.obtener_alertas_atl(limite=50) or []:
            aid = str(alert.get("appid", ""))
            titulo = str(alert.get("titulo", ""))
            if q_norm in normalizar_texto(f"{titulo} {aid}"):
                key = ("atl", aid)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                precio = float(alert.get("precio_usd", 0.0) or 0.0)
                desc = int(alert.get("desc_pct", 0) or 0)
                results.append({
                    "kind": "Récord ATL",
                    "id": aid,
                    "title": titulo,
                    "subtitle": f"Mínimo histórico: ${precio:.2f} USD (-{desc}%)",
                    "tab": "atl",
                    "url": f"https://store.steampowered.com/app/{aid}",
                    "badge": f"-{desc}%",
                })

        return {"ok": True, "results": results[:25]}

    def get_patch_notes(self) -> List[Dict[str, Any]]:
        """Devuelve el historial de versiones de SteamScope."""
        return PATCH_NOTES

    def check_updates(self) -> Dict[str, Any]:
        """Consulta GitHub version.json (con fallback a Releases API) comparando con APP_VERSION sin lanzar excepciones."""
        update_url = str(self.config.datos.get("update_url") or UPDATE_JSON_URL)
        last_error: Optional[str] = None
        latest_raw = ""
        download_url = ""
        expected_sha256 = ""
        notas: List[str] = []

        try:
            resp = HTTP_SESSION.get(update_url, timeout=5)
            if resp.status_code == 200:
                data = resp.json() or {}
                if data.get("version"):
                    latest_raw = str(data.get("version"))
                    download_url = str(data.get("url") or FALLBACK_RELEASES_WEB)
                    expected_sha256 = _normalize_sha256(data.get("sha256") or "")
                    raw_notas = data.get("notas") or data.get("changelog") or []
                    if isinstance(raw_notas, list):
                        notas = [str(n) for n in raw_notas if str(n).strip()]
                    elif isinstance(raw_notas, str):
                        notas = [ln.strip() for ln in raw_notas.splitlines() if ln.strip()]
                else:
                    last_error = "version.json sin campo 'version'"
            else:
                last_error = f"HTTP {resp.status_code}"
        except Exception as exc:
            last_error = str(exc)

        if not latest_raw:
            try:
                r_gh = HTTP_SESSION.get(GITHUB_API_RELEASES, timeout=5)
                if r_gh.status_code == 200:
                    gh_data = r_gh.json() or {}
                    tag = str(gh_data.get("tag_name") or "").strip()
                    if tag:
                        latest_raw = tag
                        setup_url = None
                        setup_sha = ""
                        exe_url = None
                        exe_sha = ""
                        for asset in gh_data.get("assets", []) or []:
                            if not isinstance(asset, dict):
                                continue
                            aname = str(asset.get("name") or "").lower()
                            if aname.endswith(".exe"):
                                asset_sha = _normalize_sha256(asset.get("digest") or "")
                                if "setup" in aname or "instalador" in aname:
                                    setup_url = asset.get("browser_download_url")
                                    setup_sha = asset_sha
                                    break
                                if not exe_url:
                                    exe_url = asset.get("browser_download_url")
                                    exe_sha = asset_sha
                        download_url = str(setup_url or exe_url or gh_data.get("html_url") or FALLBACK_RELEASES_WEB)
                        expected_sha256 = setup_sha if setup_url else exe_sha
                        body_txt = str(gh_data.get("body") or "")
                        notas = [ln.strip() for ln in body_txt.splitlines() if ln.strip()]
                    else:
                        last_error = "Release sin tag_name"
                else:
                    last_error = f"HTTP {r_gh.status_code}"
            except Exception as exc:
                last_error = str(exc)

        if not latest_raw:
            return {
                "ok": False,
                "has_update": False,
                "current_version": APP_VERSION,
                "error": last_error or "Error desconocido",
                "fallback_url": FALLBACK_RELEASES_WEB,
            }

        latest_clean = latest_raw.lstrip("vV")
        has_update = _parse_version_tuple(latest_clean) > _parse_version_tuple(APP_VERSION)
        return {
            "ok": True,
            "has_update": has_update,
            "current_version": APP_VERSION,
            "latest_version": latest_clean,
            "url": download_url or FALLBACK_RELEASES_WEB,
            "sha256": expected_sha256,
            "notas": notas,
            "fallback_url": FALLBACK_RELEASES_WEB,
        }

    def get_update_progress(self) -> Dict[str, Any]:
        """Devuelve el estado actual de descarga e instalación de la actualización."""
        with self._update_lock:
            return dict(self._update_state)

    def _set_update_state(self, **kwargs: Any) -> None:
        with self._update_lock:
            self._update_state.update(kwargs)
            pct = float(self._update_state.get("pct", 0.0))
            status = str(self._update_state.get("status", ""))
        if self._on_update_progress is not None:
            try:
                self._on_update_progress(pct, status)
            except Exception:
                pass

    def download_and_install_update(self, download_url: str, expected_sha256: str = "") -> Dict[str, Any]:
        """Descarga el Setup oficial en segundo plano, valida su firma PE / SHA-256 y lanza la actualización silenciosa."""
        url = (download_url or "").strip()
        if not url.lower().startswith("https://") or not url.lower().endswith(".exe"):
            return {"ok": False, "error": "URL de instalador inválida (debe ser HTTPS y terminar en .exe)."}

        raw_sha = str(expected_sha256 or "").strip()
        clean_sha = _normalize_sha256(raw_sha)
        if raw_sha and not clean_sha:
            return {"ok": False, "error": "Hash SHA-256 esperado inválido."}

        with self._update_lock:
            if self._update_state.get("running"):
                return {"ok": False, "error": "Ya hay una descarga de actualización en curso."}
            self._update_state = {
                "running": True,
                "pct": 0.0,
                "status": "Iniciando descarga...",
                "error": "",
                "done": False,
            }

        threading.Thread(target=self._run_update_download, args=(url, clean_sha), daemon=True).start()
        return {"ok": True, "started": True}

    def _shell_execute_runas(self, exe_path: str, params: str) -> int:
        """Lanza un ejecutable solicitando elevación UAC mediante ShellExecuteW."""
        return int(
            ctypes.windll.shell32.ShellExecuteW(
                None,
                "runas",
                exe_path,
                params,
                os.path.dirname(exe_path) or None,
                1,
            )
        )

    def _launch_installer_executable(
        self, destino: str, clean_env: Dict[str, str], args: str = "/SILENT"
    ) -> None:
        """Ejecuta el instalador con entorno sanitizado y fallback UAC ante WinError 740."""
        creationflags = 0
        if sys.platform.startswith("win"):
            creationflags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

        try:
            subprocess.Popen(
                [destino, args],
                env=clean_env,
                creationflags=creationflags,
                close_fds=True,
            )
        except OSError as exc:
            if sys.platform.startswith("win") and getattr(exc, "winerror", None) == 740:
                rc = self._shell_execute_runas(destino, args)
                if rc <= 32:
                    raise RuntimeError(
                        "Se canceló o rechazó la elevación de permisos (UAC) para instalar la actualización."
                    )
                return
            raise

    def _run_update_download(self, url_exe: str, expected_sha256: str = "") -> None:
        destino = os.path.join(tempfile.gettempdir(), "SteamScope_Update_Setup.exe")
        part_path = f"{destino}.part"
        clean_sha = _normalize_sha256(expected_sha256)
        try:
            r = HTTP_SESSION.get(url_exe, stream=True, timeout=20)
            if r.status_code != 200:
                raise RuntimeError(f"Error HTTP {r.status_code} al descargar el instalador.")

            total_len = int(r.headers.get("content-length", 0) or 0)
            descargado = 0
            hasher = hashlib.sha256()
            with open(part_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    f.write(chunk)
                    hasher.update(chunk)
                    descargado += len(chunk)
                    if total_len > 0:
                        pct = round(min(99.0, (descargado / total_len) * 100.0), 1)
                        self._set_update_state(pct=pct, status="Descargando instalador...")

            if descargado < 1024 * 1024:
                try:
                    if os.path.exists(part_path):
                        os.remove(part_path)
                except OSError:
                    pass
                raise RuntimeError("El archivo descargado está incompleto o no es un instalador válido.")

            with open(part_path, "rb") as f_chk:
                if f_chk.read(2) != b"MZ":
                    try:
                        if os.path.exists(part_path):
                            os.remove(part_path)
                    except OSError:
                        pass
                    raise RuntimeError("El archivo descargado no es un ejecutable válido de Windows.")

            if clean_sha and hasher.hexdigest().lower() != clean_sha:
                try:
                    if os.path.exists(part_path):
                        os.remove(part_path)
                except OSError:
                    pass
                raise RuntimeError("La verificación de integridad SHA-256 del instalador falló. Descarga cancelada por seguridad.")

            os.replace(part_path, destino)

            clean_env = os.environ.copy()
            for k in list(clean_env.keys()):
                if "_MEI" in k or k.startswith("_PYI_") or k.startswith("PYTHON"):
                    clean_env.pop(k, None)

            self._launch_installer_executable(destino, clean_env, "/SILENT")

            self._set_update_state(pct=100.0, status="Instalando actualización...", done=True, running=False)
            time.sleep(0.6)
            if self._on_quit is not None:
                try:
                    self._on_quit()
                except Exception:
                    pass
        except Exception as exc:
            try:
                if os.path.exists(part_path):
                    os.remove(part_path)
            except OSError:
                pass
            self._set_update_state(running=False, done=False, error=str(exc), status="Error al actualizar")

    def get_cart_share_text(self) -> Dict[str, Any]:
        """Genera un resumen legible del changuito actual listo para compartir por chat o Discord."""
        cart = self.get_cart()
        items = cart.get("items") or []
        if not items:
            return {"ok": False, "error": "Tu changuito está vacío."}

        s = cart.get("summary") or {}
        lines = [f"🛒 Mi Changuito en SteamScope 3 ({len(items)} juego{'s' if len(items) != 1 else ''}):"]
        for it in items:
            titulo = str(it.get("titulo") or f"App {it.get('appid', '')}").strip()
            desc = int(it.get("descuento", 0) or 0)
            precio = float(it.get("precio_oferta_usd", 0.0) or 0.0)
            desc_tag = f" (-{desc}%)" if desc > 0 else ""
            lines.append(f"• {titulo}{desc_tag}: ${precio:.2f} USD")

        lines.append("")
        lines.append(f"💵 Total USD: ${float(s.get('total_usd', 0.0)):.2f} USD")
        lines.append(f"💳 ARS Tarjeta: ${int(s.get('total_ars_tarjeta', 0)):,} ARS".replace(",", "."))
        lines.append(f"🪙 ARS Cripto: ${int(s.get('total_ars_cripto', 0)):,} ARS".replace(",", "."))
        lines.append(
            f"🎉 Ahorro: ${float(s.get('ahorro_usd', 0.0)):.2f} USD ({int(s.get('ahorro_pct', 0))}% OFF)"
        )
        budget_usd = float(s.get("budget_usd", 0.0) or 0.0)
        if budget_usd > 0:
            lines.append(
                f"🎯 Presupuesto: {s.get('budget_pct', 0.0)}% de ${budget_usd:.2f} USD"
            )
        return {"ok": True, "text": "\n".join(lines)}

    def open_external_url(self, url: str) -> Dict[str, Any]:
        """Abre un enlace externo validando esquema seguro."""
        cleaned = (url or "").strip()
        if not cleaned.startswith(("https://", "http://", "steam://")):
            return {"ok": False, "error": "Esquema de URL no permitido."}
        try:
            if self._on_open_url is not None:
                self._on_open_url(cleaned)
            else:
                webbrowser.open(cleaned)
            return {"ok": True, "url": cleaned}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def resolve_steam_cover(self, appid: str) -> Dict[str, Any]:
        """Resuelve y cachea en SQLite la portada oficial real (incluye rutas con hash SHA-1)."""
        aid = str(appid or "").strip()
        if not aid:
            return {"ok": False, "appid": "", "url": ""}
        cached = self.db.get_cover_url(aid)
        if cached:
            return {"ok": True, "appid": aid, "url": cached, "cached": True}
        try:
            resp = HTTP_SESSION.get(
                "https://store.steampowered.com/api/appdetails",
                params={"appids": aid, "filters": "basic"},
                timeout=5,
            )
            if resp.status_code == 200:
                payload = resp.json() or {}
                node = payload.get(aid) if isinstance(payload, dict) else None
                data = node.get("data") if isinstance(node, dict) else None
                if isinstance(data, dict):
                    url = str(data.get("header_image") or data.get("capsule_image") or "").strip()
                    if url:
                        self.db.save_cover_url(aid, url)
                        return {"ok": True, "appid": aid, "url": url, "cached": False}
        except Exception:
            pass
        return {"ok": False, "appid": aid, "url": ""}
