"""Tests End-to-End (E2E) de l'interface utilisateur web et mobile (PWA) via Playwright."""
import mimetypes
import os

import pytest

_pw = pytest.importorskip("playwright.sync_api")
Page = _pw.Page
sync_playwright = _pw.sync_playwright

from config import STATIC_DIR
from routers.dashboard import render_spa_html

APP_ORIGIN = "http://nobis.local"


_STATIC_PREFIXES = (
    f"{APP_ORIGIN}/static/",
    f"{APP_ORIGIN}/css/",
    f"{APP_ORIGIN}/js/",
    f"{APP_ORIGIN}/vendor/",
    f"{APP_ORIGIN}/assets/",
)
_MOCK_API_RESPONSES = {
    "/api/latest": '''{
        "latest": {
            "status_code": 5, "status_label": "TRAVAIL (Normal)",
            "temp_ambient": 20.5, "temp_amb_setpoint": 21.0,
            "temp_fumes": 165.0, "pellet_hopper_pct": 82.0, "pellet_daily_kg": 4.5
        },
        "comm_status": {"connected": true, "comm_mode": "simulation"}
    }''',
    "/api/silence/status": '{"active": false}',
    "/api/dashboard": '{"series": [], "latest": {"status_code": 5, "pellet_hopper_pct": 82.0}}',
    "/api/system/mobile-app/android": '{"status": "ok", "requested_channel": "next", "resolved_channel": "next", "release_tag": "next-prerelease", "apk_version": "2.0.3", "server_version": "2.0.3", "asset_name": "StoveCockpit-next.apk", "size_bytes": 10485760, "download_url": "https://github.com/malexxx/Stove-Cockpit/releases/download/next-prerelease/StoveCockpit-next.apk", "html_url": "https://github.com/malexxx/Stove-Cockpit/releases/tag/next-prerelease", "is_debug": false, "fallback_used": false}',
}


def _fulfill_api_route(route, url: str) -> None:
    if "/api/events" in url:
        route.abort()
        return
    body = next((payload for key, payload in _MOCK_API_RESPONSES.items() if key in url), '{"status": "ok"}')
    route.fulfill(status=200, content_type="application/json", body=body)


def _fulfill_static_route(route, url: str) -> None:
    rel_path = url.split(APP_ORIGIN + "/", 1)[1].split("?", 1)[0]
    if rel_path.startswith("static/"):
        rel_path = rel_path.split("static/", 1)[1]
    disk_path = os.path.realpath(os.path.join(STATIC_DIR, rel_path))
    static_root = os.path.realpath(STATIC_DIR)
    if disk_path.startswith(static_root + os.sep) and os.path.isfile(disk_path):
        ctype, _ = mimetypes.guess_type(disk_path)
        with open(disk_path, "rb") as fh:
            route.fulfill(status=200, content_type=ctype or "application/octet-stream", body=fh.read())
        return
    route.fulfill(status=404, body="Not Found")


def _attach_app_routes(page: Page, backend_version: str = "0.0.9") -> None:
    """Sert la SPA assemblée, les fichiers statiques depuis le disque et mocke les endpoints /api/*."""
    assembled_html = render_spa_html()

    def handle_route(route):
        url = route.request.url
        if url == f"{APP_ORIGIN}/health":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=f'{{"status": "healthy", "version": "{backend_version}", "backend_version": "{backend_version}", "docker_version": "v{backend_version}"}}',
            )
        elif url.startswith(f"{APP_ORIGIN}/api/"):
            _fulfill_api_route(route, url)
        elif url.startswith(_STATIC_PREFIXES):
            _fulfill_static_route(route, url)
        elif url in (APP_ORIGIN, f"{APP_ORIGIN}/"):
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=assembled_html)
        else:
            route.abort()

    page.route("**/*", handle_route)


@pytest.fixture(scope="module")
def browser_instance():
    """Lance une instance de navigateur Chromium headless pour les tests E2E."""
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as e:
            pytest.skip(f"Navigateur Chromium Playwright non disponible : {e}")
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def page(browser_instance):
    """Crée une nouvelle page / onglet isolé avec intercepteur SPA/Static/API."""
    context = browser_instance.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    _attach_app_routes(page)
    yield page
    context.close()


def test_ui_page_title_and_main_structure(page: Page):
    """Vérifie le chargement 100 % hors-ligne (0 CDN externe), Tailwind statique, Chart.js local et 0 erreur JS."""
    page_errors = []
    external_urls = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.on("request", lambda req: external_urls.append(req.url) if not req.url.startswith(APP_ORIGIN) and not req.url.startswith("data:") else None)
    page.goto(f"{APP_ORIGIN}/", wait_until="load")
    assert "Stove Cockpit" in page.title()

    main = page.locator("main")
    assert main.is_visible()
    tab_control = page.locator("#tab-control")
    assert tab_control.is_visible()

    # Aucune requête vers des CDN tiers (Tailwind / jsDelivr) — PWA 100 % autonome
    assert external_urls == [], f"Requêtes externes détectées : {external_urls}"
    # Chart.js local chargé et styles Tailwind pré-compilés effectivement appliqués
    assert page.evaluate("() => typeof window.Chart === 'function'")
    assert page.evaluate("() => getComputedStyle(document.querySelector('#pellets-modal')).display") == "none"
    assert page.evaluate("() => getComputedStyle(document.querySelector('header')).display") == "flex"
    assert page_errors == [], f"Erreurs JS au chargement modulaire : {page_errors}"


def test_ui_tab_navigation(page: Page):
    """Vérifie le basculement fonctionnel entre les onglets et l'ouverture de la popup Pellets depuis le header."""
    page.goto(f"{APP_ORIGIN}/", wait_until="load")
    page.wait_for_function("() => window.stoveProvider && window.stoveProvider.servedByContainer === true")

    assert page.locator("#tab-control").count() > 0
    assert page.locator("#tab-pellets").count() == 0
    assert page.locator("button[data-tab='tab-pellets']").count() == 0
    assert page.locator("#pellets-modal").count() > 0
    assert page.locator("#tab-chrono").count() > 0
    assert page.locator("#tab-dashboard").count() > 0
    assert page.locator("#tab-advisor").count() > 0
    assert page.locator("#tab-installer").count() > 0

    hopper_btn = page.locator("#hdr-hopper-pill")
    assert hopper_btn.is_visible()
    hopper_btn.click()
    assert page.locator("#pellets-modal").is_visible()
    page.locator("#pellets-modal button[aria-label='Fermer Pellets']").click()
    assert not page.locator("#pellets-modal").is_visible()


def test_ui_modals_presence(page: Page):
    """Vérifie la présence des fenêtres modales (Silence, Matter, Actions, Cartographie Cloud)."""
    page.goto(f"{APP_ORIGIN}/", wait_until="domcontentloaded")
    assert page.locator("#silence-modal").count() > 0
    assert page.locator("#matter-modal").count() > 0
    assert page.locator("#action-modal").count() > 0
    assert page.locator("#agua-regmap-modal").count() > 0


def test_ui_mobile_viewport_and_bottom_nav(browser_instance):
    """Vérifie la disposition responsive sur smartphone (iPhone/Pixel 375x667)."""
    context = browser_instance.new_context(viewport={"width": 375, "height": 667})
    page = context.new_page()
    _attach_app_routes(page)
    page.goto(f"{APP_ORIGIN}/", wait_until="domcontentloaded")

    bottom_nav = page.locator("nav.fixed.bottom-0")
    assert bottom_nav.is_visible()
    context.close()


def test_ui_measured_temp_formatting_omits_trailing_zero(page: Page):
    """Vérifie que formatMeasuredTemp masque .0 pour les valeurs entières et conserve les décimales réelles."""
    page.goto(f"{APP_ORIGIN}/", wait_until="load")

    # Vérification unitaire de l'utilitaire JS et du rendu Tri-Arc (entiers vs décimales)
    results = page.evaluate("""() => {
        const unit = {
            int22: formatMeasuredTemp(22.0),
            int17: formatMeasuredTemp(17),
            frac205: formatMeasuredTemp(20.5),
            zero: formatMeasuredTemp(0),
            fallback: formatMeasuredTemp(null, 19),
        };
        applyDashboardState({
            latest: {
                status_code: 5,
                status_label: "TRAVAIL (Normal)",
                temp_ambient: 22.0,
                temp_amb_setpoint: 19.0,
                duct_left_temp: 17.0,
                duct_left_setpoint: 20.0,
                duct_right_temp: 18.0,
                duct_right_setpoint: 20.0,
            }
        }, false);
        const ambHtmlInt = document.getElementById("triarc-slide-AMB").textContent;
        const sxHtmlInt = document.getElementById("triarc-slide-SX").textContent;

        applyDashboardState({
            latest: {
                status_code: 5,
                status_label: "TRAVAIL (Normal)",
                temp_ambient: 20.5,
                temp_amb_setpoint: 21.0,
                duct_left_temp: 17.5,
                duct_left_setpoint: 20.0,
                duct_right_temp: 18.0,
                duct_right_setpoint: 20.0,
            }
        }, false);
        const ambHtmlFrac = document.getElementById("triarc-slide-AMB").textContent;
        return { unit, ambHtmlInt, sxHtmlInt, ambHtmlFrac };
    }""")

    assert results["unit"] == {
        "int22": "22",
        "int17": "17",
        "frac205": "20.5",
        "zero": "0",
        "fallback": "19",
    }
    assert "22°" in results["ambHtmlInt"]
    assert "22.0°" not in results["ambHtmlInt"]
    assert "17°" in results["ambHtmlInt"]
    assert "17.0°" not in results["ambHtmlInt"]
    assert "18°" in results["ambHtmlInt"]
    assert "18.0°" not in results["ambHtmlInt"]
    assert "17°" in results["sxHtmlInt"]
    assert "17.0°" not in results["sxHtmlInt"]
    assert "20.5°" in results["ambHtmlFrac"]
    assert "17.5°" in results["ambHtmlFrac"]


def test_ui_supervision_chart_dates_dd_mm(page: Page):
    """Vérifie que l'axe temporel des graphiques de Supervision et la barre pointeur affichent JJ/MM."""
    page.goto(f"{APP_ORIGIN}/", wait_until="load")
    page.wait_for_function("() => window.stoveProvider && window.stoveProvider.servedByContainer === true")

    res = page.evaluate("""() => {
        switchTab("tab-dashboard");
        applyDashboardState({
            latest: {
                status_code: 5,
                status_label: "TRAVAIL (Normal)",
                temp_ambient: 20.5,
                temp_fumes: 165.0
            },
            series: [
                { timestamp: "2026-11-23 08:15:00", status_code: 5, temp_ambient: 19.5, temp_fumes: 150 },
                { timestamp: "2026-11-23 18:35:00", status_code: 5, temp_ambient: 20.5, temp_fumes: 165 },
                { timestamp: "2026-12-05 09:00:00", status_code: 5, temp_ambient: 21.0, temp_fumes: 170 }
            ]
        }, true);
        setSynchronizedHoverIndex(1, 50);
        return {
            pane1Labels: chartPane1.data.labels.slice(),
            pane2Labels: chartPane2.data.labels.slice(),
            hoverText: document.getElementById("hover-timestamp").textContent
        };
    }""")

    expected_labels = ["23/11 08:15", "23/11 18:35", "05/12 09:00"]
    assert res["pane1Labels"] == expected_labels
    assert res["pane2Labels"] == expected_labels
    assert res["hoverText"] == "23/11/2026 18:35:00"


def test_ui_pellets_tab_no_scrollbars_on_smartphone(browser_instance):
    """Vérifie l'absence d'ascenseur horizontal dans la popup Pellets et ses accordéons Stock/Prévision sur smartphone."""
    for width, height in ((360, 640), (375, 667), (390, 844)):
        context = browser_instance.new_context(viewport={"width": width, "height": height})
        page = context.new_page()
        _attach_app_routes(page)
        page.goto(f"{APP_ORIGIN}/", wait_until="load")
        page.wait_for_function("() => window.stoveProvider && window.stoveProvider.servedByContainer === true")
        metrics = page.evaluate("""() => {
            applyDashboardState({
                latest: {
                    status_code: 5,
                    status_label: "TRAVAIL (Normal)",
                    pellet_hopper_pct: 78,
                    pellet_rate_kgh: 1.15,
                    pellet_daily_kg: 12.4,
                    conso_week_kg: 78.5,
                    conso_month_kg: 312.0,
                    runway_days_est: 24,
                    popup_pellet_open: 0,
                    popup_pellet_empty: 0
                },
                settings: { pellet_bags_stock: 42, pellet_bag_price_eur: 5.8, hopper_capacity_kg: 35 }
            }, false);
            openPelletsModal();
            const doc = document.documentElement;
            const dialog = document.querySelector("#pellets-modal > div");
            return {
                scrollWidth: doc.scrollWidth,
                clientWidth: doc.clientWidth,
                dialogRight: dialog.getBoundingClientRect().right,
                viewportWidth: window.innerWidth,
            };
        }""")

        assert metrics["scrollWidth"] <= metrics["clientWidth"], f"Ascenseur horizontal sur {width}x{height}: {metrics}"
        assert metrics["dialogRight"] <= metrics["viewportWidth"] + 1, f"Dépassement modal sur {width}x{height}: {metrics}"

        page.locator("#pellets-modal button[aria-label='Explication DJU']").click()
        assert page.locator("#action-modal").is_visible()
        page.locator("#action-modal button[onclick='closeActionModal()']").first.click()

        forecast_details = page.locator("#pellet-forecast-details")
        if forecast_details.count() > 0:
            forecast_details.locator("summary").click()
            assert forecast_details.evaluate("el => el.open") is True

        stock_details = page.locator("#pellet-stock-settings-details")
        assert stock_details.count() > 0
        stock_details.locator("summary").click()
        assert stock_details.evaluate("el => el.open") is True
        assert page.locator("#pellets-modal #cfg-bags-stock").is_visible()
        context.close()


def test_ui_brand_selector_populated_and_shows_api(page: Page):
    """Vérifie que la liste des marques est remplie, affiche l'API correspondante et gère custom."""
    page.goto(f"{APP_ORIGIN}/", wait_until="load")
    page.wait_for_function("() => window.stoveProvider && document.querySelectorAll('#cfg-agua-brand option').length === 36")

    res = page.evaluate("""() => {
        switchTab("tab-installer");
        toggleSettingsAccordion("conn", true);
        const opts = Array.from(document.querySelectorAll("#cfg-agua-brand option")).map(o => ({ v: o.value, t: o.textContent.trim() }));
        const sel = document.getElementById("cfg-agua-brand");

        sel.value = "mypiazzetta";
        onSettingsBrandChange();
        const piazzettaPreview = document.getElementById("cfg-brand-api-preview").textContent;
        const piazzettaCustomHidden = document.getElementById("cfg-custom-brand-box").classList.contains("hidden");

        sel.value = "custom";
        onSettingsBrandChange();
        const customPreviewHidden = document.getElementById("cfg-brand-api-preview").classList.contains("hidden");
        const customBoxVisible = !document.getElementById("cfg-custom-brand-box").classList.contains("hidden");

        return { count: opts.length, allNonEmpty: opts.every(o => o.t.length > 0), piazzettaPreview, piazzettaCustomHidden, customPreviewHidden, customBoxVisible };
    }""")

    assert res["count"] == 36
    assert res["allNonEmpty"] is True
    assert "https://piazzetta.agua-iot.com" in res["piazzettaPreview"]
    assert "458632" in res["piazzettaPreview"]
    assert res["piazzettaCustomHidden"] is True
    assert res["customPreviewHidden"] is True
    assert res["customBoxVisible"] is True


def test_ui_tab_active_visual_indicators(browser_instance):
    """Vérifie l'indication visuelle des onglets sélectionnés sur desktop et mobile (y compris Mode +)."""
    for viewport, btn_prefix, active_cls in (
        ({"width": 1280, "height": 800}, "btn-", "tab-active"),
        ({"width": 375, "height": 667}, "mob-btn-", "mob-tab-active"),
    ):
        context = browser_instance.new_context(viewport=viewport)
        page = context.new_page()
        _attach_app_routes(page)
        page.goto(f"{APP_ORIGIN}/", wait_until="load")
        page.wait_for_function("() => window.stoveProvider && window.stoveProvider.servedByContainer === true")

        res = page.evaluate("""({ btnPrefix, activeCls }) => {
            switchTab("tab-chrono");
            const chronoBtn = document.getElementById(btnPrefix + "tab-chrono");
            const ctrlBtn = document.getElementById(btnPrefix + "tab-control");
            const chronoActive = chronoBtn.classList.contains(activeCls);
            const chronoAria = chronoBtn.getAttribute("aria-current");
            const ctrlRemoved = !ctrlBtn.classList.contains(activeCls) && !ctrlBtn.hasAttribute("aria-current");

            // Test de tab-plus-teaser (visible hors conteneur)
            window.stoveProvider.mode = "standalone";
            applyModeVisibility();
            switchTab("tab-plus-teaser");
            const plusBtn = document.getElementById(btnPrefix + "tab-plus-teaser");
            const plusVisible = !document.getElementById("tab-plus-teaser").classList.contains("hidden");
            return {
                chronoActive,
                chronoAria,
                ctrlRemoved,
                chronoCleared: !chronoBtn.classList.contains(activeCls) && !chronoBtn.hasAttribute("aria-current"),
                plusActive: plusBtn.classList.contains(activeCls),
                plusAria: plusBtn.getAttribute("aria-current"),
                plusVisible,
            };
        }""", {"btnPrefix": btn_prefix, "activeCls": active_cls})

        assert res["chronoActive"] is True
        assert res["chronoAria"] == "page"
        assert res["ctrlRemoved"] is True
        assert res["chronoCleared"] is True
        assert res["plusVisible"] is True
        assert res["plusActive"] is True
        assert res["plusAria"] == "page"
        context.close()


def test_ui_silence_container_only(page: Page):
    """Vérifie que le mode Silence propose le minuteur en Conteneur et l'activation directe sans timer en Autonome/Démo."""
    page.goto(f"{APP_ORIGIN}/", wait_until="load")
    page.wait_for_function("() => window.stoveProvider && window.stoveProvider.servedByContainer === true")

    res = page.evaluate("""() => {
        const checkSilenceBubble = () => {
            const btn = document.querySelector("#triarc-slide-AMB button[onclick*=\\"silence\\"]");
            toggleTriArcOptionBubble("silence");
            const bubbleHtml = document.getElementById("triarc-floating-bubble")?.innerHTML || "";
            const hasTimerBubble = Boolean(document.getElementById("triarc-silence-bubble-timer"));
            const hasHoursFn = bubbleHtml.includes("setTriArcSilenceHours");
            const hasDirectBtn = bubbleHtml.includes("activateStandaloneSilence");
            const hasNoTimerLabel = bubbleHtml.includes("Sans temporisation");
            closeTriArcOptionBubble();
            return { hasBtn: Boolean(btn), hasTimerBubble, hasHoursFn, hasDirectBtn, hasNoTimerLabel };
        };

        const container = checkSilenceBubble();
        window.stoveProvider.mode = "standalone";
        applyModeVisibility();
        const standalone = checkSilenceBubble();
        window.stoveProvider.mode = "demo";
        applyModeVisibility();
        const demo = checkSilenceBubble();
        return { container, standalone, demo };
    }""")

    assert res["container"]["hasBtn"] is True
    assert res["container"]["hasTimerBubble"] is True
    assert res["container"]["hasHoursFn"] is True
    assert res["container"]["hasDirectBtn"] is False

    assert res["standalone"]["hasBtn"] is True
    assert res["standalone"]["hasTimerBubble"] is False
    assert res["standalone"]["hasDirectBtn"] is True
    assert res["standalone"]["hasNoTimerLabel"] is True

    assert res["demo"]["hasBtn"] is True
    assert res["demo"]["hasTimerBubble"] is False
    assert res["demo"]["hasDirectBtn"] is True
    assert res["demo"]["hasNoTimerLabel"] is True


def test_ui_unified_app_version(browser_instance):
    """Vérifie l'affichage adaptatif de la version (alignée vs divergente) dans l'en-tête et État Système."""
    version_file = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "VERSION"))
    with open(version_file, encoding="utf-8") as fh:
        current_ver = fh.read().strip()

    def _read_version_dom(page):
        return page.evaluate("""() => {
            switchTab("tab-installer");
            const hdrEl = document.getElementById("hdr-app-version-badge");
            const cfgEl = document.getElementById("cfg-app-version");
            return {
                hdrVer: hdrEl.textContent.trim(),
                hdrTitle: hdrEl.title,
                hdrClasses: Array.from(hdrEl.classList),
                cfgVer: cfgEl.textContent.trim(),
                cfgTitle: cfgEl.title,
                cfgClasses: Array.from(cfgEl.classList),
                legacyFront: document.getElementById("hdr-frontend-version-badge"),
                legacyBack: document.getElementById("hdr-docker-version-badge"),
                legacyDiff: document.getElementById("hdr-version-diff-badge"),
                legacyCfgFront: document.getElementById("cfg-frontend-version"),
                legacyCfgBack: document.getElementById("cfg-docker-version"),
            };
        }""")

    # 1. Versions alignées -> libellé unifié unique et style sky
    ctx_aligned = browser_instance.new_context(viewport={"width": 1280, "height": 800})
    page_aligned = ctx_aligned.new_page()
    _attach_app_routes(page_aligned, backend_version=current_ver)
    page_aligned.goto(f"{APP_ORIGIN}/", wait_until="load")
    page_aligned.wait_for_function("() => window.stoveProvider && window.stoveProvider.servedByContainer === true")

    res_aligned = _read_version_dom(page_aligned)
    assert res_aligned["hdrVer"] == f"v{current_ver}"
    assert res_aligned["cfgVer"] == f"v{current_ver}"
    assert "bg-sky-950/80" in res_aligned["hdrClasses"]
    assert "bg-amber-950/80" not in res_aligned["hdrClasses"]
    assert res_aligned["legacyFront"] is None
    assert res_aligned["legacyBack"] is None
    assert res_aligned["legacyDiff"] is None
    assert res_aligned["legacyCfgFront"] is None
    assert res_aligned["legacyCfgBack"] is None
    ctx_aligned.close()

    # 2. Versions divergentes -> double libellé App / Serveur et mise en évidence ambre
    ctx_diff = browser_instance.new_context(viewport={"width": 1280, "height": 800})
    page_diff = ctx_diff.new_page()
    _attach_app_routes(page_diff, backend_version="9.8.7")
    page_diff.goto(f"{APP_ORIGIN}/", wait_until="load")
    page_diff.wait_for_function("() => window.stoveProvider && window.stoveProvider.servedByContainer === true")

    res_diff = _read_version_dom(page_diff)
    expected_diff = f"App v{current_ver} · Serveur v9.8.7"
    assert res_diff["hdrVer"] == expected_diff
    assert res_diff["cfgVer"] == expected_diff
    assert "bg-amber-950/80" in res_diff["hdrClasses"]
    assert "bg-sky-950/80" not in res_diff["hdrClasses"]
    assert "text-amber-300" in res_diff["cfgClasses"]
    assert f"v{current_ver}" in res_diff["hdrTitle"]
    assert "v9.8.7" in res_diff["hdrTitle"]
    assert res_diff["legacyFront"] is None
    assert res_diff["legacyBack"] is None
    assert res_diff["legacyDiff"] is None
    assert res_diff["legacyCfgFront"] is None
    assert res_diff["legacyCfgBack"] is None
    ctx_diff.close()


def test_ui_cockpit_11_modes_settings_and_hydro_safety(browser_instance):
    """Vérifie le sélecteur d'interfaces dans Paramètres, les 11 vues (desktop+mobile), la barre batch et le mode Hydro."""
    modes = [
        "triarc",
        "thermostat",
        "bento",
        "faders",
        "thumb_zone",
        "cards_accordion",
        "intentions",
        "context_hmi",
        "spatial_flow",
        "vernier",
        "ambient_glass",
    ]
    for viewport in ({"width": 1280, "height": 800}, {"width": 375, "height": 667}):
        context = browser_instance.new_context(viewport=viewport)
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err, errors=page_errors: errors.append(str(err)))
        _attach_app_routes(page)
        page.goto(f"{APP_ORIGIN}/", wait_until="load")
        page.wait_for_function("() => window.stoveProvider && window.stoveProvider.servedByContainer === true")

        res = page.evaluate("""async (modesList) => {
            switchTab("tab-installer");
            toggleSettingsAccordion("cockpit_ui", true);
            const cardCount = document.querySelectorAll("#cockpit-ui-picker-grid [data-ui-mode-card]").length;

            const rendered = {};
            const noEcoBtn = {};
            for (const m of modesList) {
                await setActiveCockpitUiMode(m, { persist: false, silent: true });
                switchTab("tab-control");
                applyDashboardState({
                    latest: {
                        status_code: 5,
                        status_label: "TRAVAIL (Normal)",
                        temp_ambient: 20.4,
                        temp_amb_setpoint: 21,
                        duct_left_temp: 19.0,
                        duct_left_setpoint: 20,
                        duct_right_temp: 18.0,
                        duct_right_setpoint: 18,
                        power_actual: 3,
                        power_level: 4,
                        fan_front_speed: 3,
                        duct_left_speed: 2,
                        duct_right_speed: 0
                    }
                }, false);
                const altRoot = document.getElementById("cockpit-alt-root");
                const triCard = document.getElementById("triarc-cockpit-card");
                rendered[m] = m === "triarc"
                    ? (!triCard.classList.contains("hidden") && altRoot.classList.contains("hidden"))
                    : (triCard.classList.contains("hidden") && !altRoot.classList.contains("hidden") && altRoot.textContent.trim().length > 0);
                noEcoBtn[m] = !document.getElementById("tab-control").innerHTML.includes("toggleTriArcOptionBubble('eco')");
            }

            // Test barre de validation non-bloquante sur une nouvelle vue
            await setActiveCockpitUiMode("thermostat", { persist: false, silent: true });
            cockpitStepTemp("AMB", 1);
            const pendingVisible = Boolean(document.getElementById("cockpit-pending-bar"));
            cancelTriArcPendingChanges();
            const pendingCleared = !document.getElementById("cockpit-pending-bar");

            // Test profil Hydro sans canalisation et sans ventilateur frontal
            window.currentCapabilities = {
                stove_type: "hydro",
                temp_unit: "°C",
                temp_label: "Eau",
                temp_min: 40,
                temp_max: 80,
                power_min: 1,
                power_max: 5,
                has_fan_front: false,
                fan_min: 0,
                fan_max: 0,
                ducts: [],
                has_auto: true,
                has_boost: false,
                has_eco: true,
            };
            const hydroOk = {};
            for (const m of modesList) {
                await setActiveCockpitUiMode(m, { persist: false, silent: true });
                hydroOk[m] = m === "triarc"
                    ? document.getElementById("triarc-slide-AMB").textContent.trim().length > 0
                    : document.getElementById("cockpit-alt-root").textContent.trim().length > 0;
            }
            return { cardCount, rendered, noEcoBtn, pendingVisible, pendingCleared, hydroOk };
        }""", modes)

        assert res["cardCount"] == 11
        assert all(res["rendered"].values()), f"Rendu incomplet sur {viewport}: {res['rendered']}"
        assert all(res["noEcoBtn"].values()), f"Bouton Eco encore présent sur {viewport}: {res['noEcoBtn']}"
        assert res["pendingVisible"] is True
        assert res["pendingCleared"] is True
        assert all(res["hydroOk"].values()), f"Erreur profil Hydro sur {viewport}: {res['hydroOk']}"
        assert page_errors == [], f"Erreurs JS sur {viewport}: {page_errors}"
        context.close()


def test_ui_ux_uniformity_and_mobile_plus_activation(browser_instance):
    """Vérifie Pending Bar Tri-Arc, bouton ON vert/rouge, pictos Auto barrés, SX/DX, indicateurs mobile et activation Mode +."""
    context = browser_instance.new_context(viewport={"width": 375, "height": 667})
    page = context.new_page()
    page_errors = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    _attach_app_routes(page)
    page.goto(f"{APP_ORIGIN}/", wait_until="load")
    page.wait_for_function("() => window.stoveProvider && window.stoveProvider.servedByContainer === true")

    res = page.evaluate("""async () => {
        // 1. Vérifier libellé Work -> TRAVAIL / Normal et bouton OFF rouge quand st=5
        applyDashboardState({
            latest: {
                status_code: 5,
                status_label: "Work",
                temp_ambient: 20.0,
                temp_amb_setpoint: 21,
                fan_front_speed: 3,
                fun_auto_set: 0
            }
        }, false);
        const phaseText = document.getElementById("triarc-slide-AMB").textContent;
        const pwrBtnOff = document.querySelector("#triarc-slide-AMB button[onclick='handleDynamicPowerAction()']");
        const offIsRose = pwrBtnOff.className.includes("bg-rose-600");

        // 2. Bouton ON vert quand st=0
        applyDashboardState({
            latest: { status_code: 0, status_label: "OFF (Éteint)", temp_ambient: 19.0, temp_amb_setpoint: 21, fan_front_speed: 3, fun_auto_set: 0 }
        }, false);
        const pwrBtnOn = document.querySelector("#triarc-slide-AMB button[onclick='handleDynamicPowerAction()']");
        const onIsEmerald = pwrBtnOn.className.includes("bg-emerald-600");

        // 3. Pending Bar généralisée sur Tri-Arc (pas de modale bloquante)
        cockpitStepTemp("AMB", 1);
        const triArcPendingExists = Boolean(document.querySelector("#triarc-pending-bar-slot #cockpit-pending-bar"));
        cancelTriArcPendingChanges();

        // 4. Pictos Auto barrés (1=Flamme barrée, 3=Ventil barré, 2=aucun barré)
        const countSlashes = () => {
            const btn = document.querySelector("#triarc-slide-AMB button[onclick=\\"toggleTriArcOptionBubble('auto')\\"]");
            return btn ? btn.querySelectorAll("line").length : -1;
        };
        applyDashboardState({ latest: { status_code: 5, fan_front_speed: 8, fun_auto_set: 0 } }, false);
        const slashVentOnly = countSlashes();
        applyDashboardState({ latest: { status_code: 5, fan_front_speed: 3, fun_auto_set: 1 } }, false);
        const slashFlameOnly = countSlashes();
        applyDashboardState({ latest: { status_code: 5, fan_front_speed: 8, fun_auto_set: 1 } }, false);
        const slashAutoBoth = countSlashes();

        // 5. Monopage sur smartphone : #triarc-cockpit-card masqué en mode alternatif (display:none) et ordre SX -> Salon -> DX
        await setActiveCockpitUiMode("thermostat", { persist: false, silent: true });
        const triCardDisplayAlt = getComputedStyle(document.getElementById("triarc-cockpit-card")).display;
        const zoneOrder = Array.from(document.querySelectorAll("#cockpit-alt-root button[onclick^='cockpitSelectZone']"))
            .map(b => b.getAttribute("onclick"));

        // 6. Activation Mode + sur smartphone (standalone -> container) met à jour la barre basse & header
        window.stoveProvider.servedByContainer = false;
        window.stoveProvider.mode = "standalone";
        applyModeVisibility();
        const standaloneDashboardDisplay = getComputedStyle(document.getElementById("mob-btn-tab-dashboard")).display;
        const standalonePlusDisplay = getComputedStyle(document.getElementById("mob-btn-tab-plus-teaser")).display;

        document.getElementById("cfg-app-mode").value = "container";
        document.getElementById("cfg-plus-url").value = window.location.origin;
        document.getElementById("cfg-plus-token").value = "tok-test";
        await savePlusModeSettings();
        const plusActiveMode = window.stoveProvider.getMode();
        const containerDashboardDisplay = getComputedStyle(document.getElementById("mob-btn-tab-dashboard")).display;
        const containerPlusDisplay = getComputedStyle(document.getElementById("mob-btn-tab-plus-teaser")).display;
        const containerHopperDisplay = getComputedStyle(document.getElementById("hdr-hopper-pill")).display;

        return {
            phaseText,
            offIsRose,
            onIsEmerald,
            triArcPendingExists,
            slashVentOnly,
            slashFlameOnly,
            slashAutoBoth,
            triCardDisplayAlt,
            zoneOrder,
            standaloneDashboardDisplay,
            standalonePlusDisplay,
            plusActiveMode,
            containerDashboardDisplay,
            containerPlusDisplay,
            containerHopperDisplay,
        };
    }""")

    assert "TRAVAIL" in res["phaseText"] and "Work" not in res["phaseText"]
    assert res["offIsRose"] is True
    assert res["onIsEmerald"] is True
    assert res["triArcPendingExists"] is True
    assert res["slashVentOnly"] == 1
    assert res["slashFlameOnly"] == 1
    assert res["slashAutoBoth"] == 0
    assert res["triCardDisplayAlt"] == "none"
    assert res["zoneOrder"] == ["cockpitSelectZone('SX')", "cockpitSelectZone('AMB')", "cockpitSelectZone('DX')"]
    assert res["standaloneDashboardDisplay"] == "none"
    assert res["standalonePlusDisplay"] == "flex"
    assert res["plusActiveMode"] == "container"
    assert res["containerDashboardDisplay"] == "flex"
    assert res["containerPlusDisplay"] == "none"
    assert res["containerHopperDisplay"] == "flex"
    assert page_errors == [], f"Erreurs JS: {page_errors}"
    context.close()


def test_ui_mode_buttons_uniform_icon_only_and_single_settings_accordion(browser_instance):
    """Vérifie boutons de mode identiques sans libellé, boost programmé horloge agrandie et accordéons Paramètres uniques."""
    modes = [
        "triarc",
        "thermostat",
        "bento",
        "faders",
        "thumb_zone",
        "cards_accordion",
        "intentions",
        "context_hmi",
        "spatial_flow",
        "vernier",
        "ambient_glass",
    ]
    context = browser_instance.new_context(viewport={"width": 375, "height": 667})
    page = context.new_page()
    page_errors = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    _attach_app_routes(page)
    page.goto(f"{APP_ORIGIN}/", wait_until="load")
    page.wait_for_function("() => window.stoveProvider && window.stoveProvider.servedByContainer === true")

    res = page.evaluate("""async (modesList) => {
        // 1. Boost programmé (pwf=2) + boutons sans libellé sur les 11 interfaces
        const perMode = {};
        const forbiddenLabels = ["Silence", "Auto", "Ventil", "Flamme", "Clima", "Boost", "Actif", "Prog"];
        for (const m of modesList) {
            await setActiveCockpitUiMode(m, { persist: false, silent: true });
            if (m === "ambient_glass" && cockpitAltState.sheet !== "modes") {
                cockpitOpenSheet("modes");
            }
            applyDashboardState({
                latest: {
                    status_code: 5,
                    status_label: "TRAVAIL (Normal)",
                    temp_ambient: 20.5,
                    temp_amb_setpoint: 21,
                    power_actual: 4,
                    power_level: 4,
                    fan_front_speed: 3,
                    fun_auto_set: 0,
                    fun_pwf_set: 2
                }
            }, false);
            const scope = m === "triarc"
                ? document.getElementById("triarc-slide-AMB")
                : document.getElementById("cockpit-alt-root");
            const modeBtns = Array.from(scope.querySelectorAll("button[onclick^=\\"toggleTriArcOptionBubble(\\"]"));
            const boostBtn = scope.querySelector("button[onclick=\\"toggleTriArcOptionBubble('boost')\\"]");
            const boostClockSpan = boostBtn ? boostBtn.querySelector("span[aria-hidden='true']") : null;
            const texts = modeBtns.map(b => b.textContent.replace(/\\s+/g, " ").trim());
            const hasForbiddenText = texts.some(t => forbiddenLabels.some(lbl => t.includes(lbl)));
            perMode[m] = {
                btnCount: modeBtns.length,
                hasForbiddenText,
                boostHasBiggerClock: Boolean(boostClockSpan && boostClockSpan.textContent.includes("⏱️") && boostClockSpan.className.includes("text-[14px]")),
            };
            if (m === "ambient_glass") cockpitCloseSheet();
        }

        // 2. Onglet Paramètres : toutes les bulles réduites à l'ouverture, une seule dépliée à la fois
        switchTab("tab-installer");
        const accBodies = () => Array.from(document.querySelectorAll(".settings-acc-body"));
        const initialOpenCount = accBodies().filter(el => getComputedStyle(el).display !== "none").length;

        toggleSettingsAccordion("cockpit_ui");
        const afterFirstOpen = accBodies().filter(el => getComputedStyle(el).display !== "none").map(el => el.id);

        toggleSettingsAccordion("conn");
        const afterSecondOpen = accBodies().filter(el => getComputedStyle(el).display !== "none").map(el => el.id);

        // Re-entrer dans Paramètres referme les bulles
        switchTab("tab-control");
        switchTab("tab-installer");
        const afterReenterCount = accBodies().filter(el => getComputedStyle(el).display !== "none").length;

        return {
            perMode,
            initialOpenCount,
            afterFirstOpen,
            afterSecondOpen,
            afterReenterCount,
        };
    }""", modes)

    for m, info in res["perMode"].items():
        assert info["btnCount"] >= 3, f"Boutons manquants sur {m}: {info}"
        assert info["hasForbiddenText"] is False, f"Libellé texte encore présent sur {m}: {info}"
        assert info["boostHasBiggerClock"] is True, f"Horloge boost programmé absente/trop petite sur {m}: {info}"

    assert res["initialOpenCount"] == 0
    assert res["afterFirstOpen"] == ["acc-body-cockpit_ui"]
    assert res["afterSecondOpen"] == ["acc-body-conn"]
    assert res["afterReenterCount"] == 0
    assert page_errors == [], f"Erreurs JS: {page_errors}"
    context.close()


def test_ui_android_apk_button_opens_modal(page: Page):
    """Vérifie le bouton dédié Vérifier / Télécharger l'APK Android dans l'onglet Paramètres."""
    page.goto(f"{APP_ORIGIN}/", wait_until="load")
    page.wait_for_function("() => window.stoveProvider && window.stoveProvider.servedByContainer === true")
    page.evaluate("() => switchTab('tab-installer')")

    apk_btn = page.locator("#btn-settings-android-apk")
    assert apk_btn.is_visible()
    apk_btn.click()
    page.wait_for_selector("#action-modal:not(.hidden)")
    assert "StoveCockpit-next.apk" in page.locator("#action-modal-message").inner_text()
    page.locator("#action-modal button[onclick='closeActionModal()']").first.click()


def test_ui_onboarding_test_connection_never_shows_object_object(browser_instance):
    """Vérifie que Tester la liaison dans l'assistant transmet le payload JSON et n'affiche jamais [object Object]."""
    context = browser_instance.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    assembled_html = render_spa_html()
    captured_bodies = []

    def handle_route(route):
        url = route.request.url
        if url == f"{APP_ORIGIN}/health":
            route.fulfill(status=200, content_type="application/json", body='{"status":"healthy","version":"2.0.4","backend_version":"2.0.4","docker_version":"v2.0.4"}')
        elif url == f"{APP_ORIGIN}/api/test-connection":
            captured_bodies.append(route.request.post_data_json)
            if len(captured_bodies) == 1:
                route.fulfill(status=200, content_type="application/json", body='{"status":"ok","mode":"agua_cloud"}')
            else:
                route.fulfill(status=422, content_type="application/json", body='{"detail":[{"loc":["body"],"msg":"Erreur validation test"}]}')
        elif url.startswith(f"{APP_ORIGIN}/api/"):
            _fulfill_api_route(route, url)
        elif url.startswith(_STATIC_PREFIXES):
            _fulfill_static_route(route, url)
        elif url in (APP_ORIGIN, f"{APP_ORIGIN}/"):
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=assembled_html)
        else:
            route.abort()

    page.route("**/*", handle_route)
    page.goto(f"{APP_ORIGIN}/", wait_until="load")
    page.wait_for_function("() => window.stoveProvider && window.stoveProvider.servedByContainer === true")

    page.evaluate("""() => {
        openOnboardingModal(false);
        selectOnboardingMode('container-init');
        document.getElementById('onb-srv-email').value = 'martin@example.com';
        document.getElementById('onb-srv-password').value = 'secret123';
    }""")
    page.evaluate("() => testOnboardingContainerInit()")
    page.wait_for_function("() => document.getElementById('onb-srv-status').textContent.includes('Liaison opérationnelle')")
    assert captured_bodies[0]["agua_email"] == "martin@example.com"

    page.evaluate("() => testOnboardingContainerInit()")
    page.wait_for_function("() => document.getElementById('onb-srv-status').textContent.includes('Erreur validation test')")
    assert "[object Object]" not in page.locator("#onb-srv-status").inner_text()
    context.close()


def test_ui_relocated_sections_and_calibration_page(browser_instance):
    """Vérifie Météo/Pellets en popup header, Tarage IA dans Copilote, Appairage sous Liaison poêle et CSS/boutons /calibration."""
    from routers.calibration import _read_calibration_wizard_html

    context = browser_instance.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    _attach_app_routes(page)
    page.goto(f"{APP_ORIGIN}/", wait_until="load")
    page.wait_for_function("() => window.stoveProvider && window.stoveProvider.servedByContainer === true")

    layout = page.evaluate("""() => {
        const accOrder = Array.from(document.querySelectorAll("#tab-installer .settings-acc-item"))
            .map(el => el.getAttribute("data-acc-id"));
        return {
            accOrder,
            weatherInModal: Boolean(document.querySelector("#weather-modal #cfg-city") && document.querySelector("#weather-modal #btn-geolocate-weather")),
            weatherInSettings: Boolean(document.querySelector("#tab-installer [data-acc-id='weather']")),
            pelletsInModal: Boolean(document.querySelector("#pellets-modal #cfg-bags-stock") && document.querySelector("#pellets-modal #cfg-hopper-capacity")),
            pelletsInSettings: Boolean(document.querySelector("#tab-installer [data-acc-id='pellets']")),
            tuningInAdvisor: Boolean(document.querySelector("#tab-advisor #pellet-quality-badge") && document.querySelector("#tab-advisor #inst-trim-pellet") && document.querySelector("#tab-advisor #inst-trim-exhaust")),
            tuningInSettings: Boolean(document.querySelector("#tab-installer [data-acc-id='tuning']")),
        };
    }""")

    assert layout["weatherInModal"] is True
    assert layout["weatherInSettings"] is False
    assert layout["pelletsInModal"] is True
    assert layout["pelletsInSettings"] is False
    assert layout["tuningInAdvisor"] is True
    assert layout["tuningInSettings"] is False
    conn_idx = layout["accOrder"].index("conn")
    pairing_idx = layout["accOrder"].index("pairing")
    assert pairing_idx == conn_idx + 1

    # Ouverture Météo depuis header -> toggle panneau localité visible
    page.locator("header button[onclick='openWeatherModal()']").click()
    assert page.locator("#weather-modal").is_visible()
    page.locator("#w-modal-settings-toggle").click()
    assert page.locator("#weather-modal #cfg-city").is_visible()
    page.locator("#weather-modal button[onclick='closeWeatherModal()']").click()

    # Vérification complète de /calibration (CSS chargé + boutons actifs sans 404 ni erreur JS)
    calib_page = context.new_page()
    calib_html = _read_calibration_wizard_html()
    calib_errors = []
    failed_assets = []
    calib_page.on("pageerror", lambda err: calib_errors.append(str(err)))

    def handle_calib_route(route):
        url = route.request.url
        if url == f"{APP_ORIGIN}/calibration":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=calib_html)
        elif url == f"{APP_ORIGIN}/api/calibration/status":
            route.fulfill(status=200, content_type="application/json", body='{"step": 1, "state": "IDLE"}')
        elif url == f"{APP_ORIGIN}/api/calibration/step1-start":
            route.fulfill(status=200, content_type="application/json", body='{"success": true}')
        elif url.startswith(_STATIC_PREFIXES):
            _fulfill_static_route(route, url)
        else:
            failed_assets.append(url)
            route.abort()

    calib_page.on("response", lambda resp: failed_assets.append(f"{resp.status}:{resp.url}") if resp.status >= 400 else None)
    calib_page.route("**/*", handle_calib_route)
    calib_page.goto(f"{APP_ORIGIN}/calibration", wait_until="load")

    calib_check = calib_page.evaluate("""() => ({
        bg: getComputedStyle(document.body).backgroundColor,
        cardRadius: getComputedStyle(document.querySelector(".card")).borderRadius,
        hasStep1Fn: typeof executeStep1 === "function",
    })""")
    assert calib_check["bg"] == "rgb(11, 15, 25)"
    assert calib_check["cardRadius"] != "0px"
    assert calib_check["hasStep1Fn"] is True

    # Test clic bouton Pré-contrôle Étape 1 -> passe à Étape 2
    calib_page.route(
        f"{APP_ORIGIN}/api/calibration/status",
        lambda route: route.fulfill(status=200, content_type="application/json", body='{"step": 2, "state": "WAITING_INITIAL_AL03"}'),
    )
    calib_page.locator("#btn-step1").click()
    calib_page.wait_for_function("() => !document.getElementById('step-view-2').classList.contains('hidden')")
    assert calib_errors == []
    assert failed_assets == []
    context.close()
