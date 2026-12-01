// =============================================================================
// MODE VISIBILITY, ONBOARDING & MULTI-MARQUES (AUTONOME vs MODE « + »)
// =============================================================================

function _normalizeContainerHttpUrl(raw) {
  let u = String(raw || "").trim().replace(/\/+$/, "");
  if (u && !/^https?:\/\//i.test(u)) {
    u = `http://${u}`;
  }
  return u;
}

function applyModeVisibility() {
  const pm = window.stoveProvider;
  const mode = pm ? pm.getMode() : "standalone";
  const isContainer = mode === "container";
  const servedByContainer = Boolean(pm?.isServedByContainer?.());
  const hidePlusTeaser = isContainer || servedByContainer || Boolean(pm?.hasEverSyncedContainer?.());

  document.querySelectorAll('[data-requires="container"]').forEach((el) => {
    el.classList.toggle("hidden", !isContainer);
  });
  document.querySelectorAll('[data-requires="container-host"]').forEach((el) => {
    el.classList.toggle("hidden", !servedByContainer);
  });
  document.querySelectorAll('[data-requires="standalone-only"]').forEach((el) => {
    el.classList.toggle("hidden", hidePlusTeaser);
  });
  document.querySelectorAll('[data-requires="client-app"]').forEach((el) => {
    el.classList.toggle("hidden", servedByContainer);
  });

  if (typeof updateConfigModalFields === "function") {
    updateConfigModalFields();
  }

  // Adapter la section Canalisations SX / DX selon les capacités détectées du poêle
  const caps = typeof getActiveCapabilities === "function" ? getActiveCapabilities() : null;
  const ductsBox = document.getElementById("cockpit-ui-ducts-rename-box");
  if (ductsBox && caps && Array.isArray(caps.ducts)) {
    ductsBox.classList.toggle("hidden", caps.ducts.length === 0);
  }

  // Rediriger si l'onglet actif n'est pas autorisé dans le mode courant
  const activeSections = ["tab-dashboard", "tab-advisor", "tab-plus-teaser"];
  for (const id of activeSections) {
    const sec = document.getElementById(id);
    const isVisible = sec && !sec.classList.contains("hidden") && sec.style.display !== "none";
    if (!isVisible) continue;
    if ((id === "tab-dashboard" || id === "tab-advisor") && !isContainer) {
      if (typeof switchTab === "function") switchTab("tab-control");
      break;
    }
    if (id === "tab-plus-teaser" && hidePlusTeaser) {
      sec.style.display = "none";
      if (typeof switchTab === "function") switchTab("tab-control");
      break;
    }
  }

  // Minuteur Silence (temporisé + retour auto) géré exclusivement par le conteneur
  if (!isContainer) {
    if (typeof closePelletsModal === "function") closePelletsModal();
    if (typeof silenceModeState !== "undefined") {
      silenceModeState = { active: false, remaining_seconds: 0, end_epoch: 0, duration_hours: 2.0 };
    }
    if (typeof closeSilenceModal === "function") closeSilenceModal();
  }
  if (typeof syncVersionBadges === "function") syncVersionBadges();
  if (typeof updateConnectionIndicator === "function") updateConnectionIndicator();
  if (typeof renderTriArcCockpit === "function") renderTriArcCockpit();
  if (typeof updateSettingsAccordionSummaries === "function") updateSettingsAccordionSummaries();

  // Résumé accordéon Option +
  const plusSum = document.getElementById("acc-sum-plus");
  if (plusSum) {
    const labels = {
      container: "✨ Mode « + » Actif (Conteneur connecté)",
      standalone: "☁️ Mode Autonome Cloud direct",
      fallback: "📶 Repli Cloud (Conteneur hors LAN)",
      demo: "🧪 Mode Démo actif",
    };
    plusSum.textContent = labels[mode] || labels.standalone;
  }
}

function _renderBrandApiPreview(previewId, brandId) {
  const box = document.getElementById(previewId);
  if (!box) return;
  if (!brandId || brandId === "custom") {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  const preset = window.stoveProvider?.getBrandPreset?.(brandId);
  if (!preset || !preset.api_url) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  const parts = [
    `<span class="text-gray-400">API :</span> <code class="font-mono text-amber-300 break-all">${escapeHtml(preset.api_url)}</code>`,
    `<span class="text-gray-400">Code client :</span> <code class="font-mono text-cyan-300">${escapeHtml(preset.customer_code || "--")}</code>`,
    `<span class="text-gray-400">Brand ID :</span> <code class="font-mono text-gray-200">${escapeHtml(preset.brand_id || "1")}</code>`,
  ];
  if (preset.brand) {
    parts.push(`<span class="text-gray-400">En-tête :</span> <code class="font-mono text-emerald-300">${escapeHtml(preset.brand)}</code>`);
  }
  const loginLine = preset.login_api_url
    ? `<div class="text-[10px] text-gray-400 truncate">Pont Auth : <code class="font-mono text-sky-300">${escapeHtml(preset.login_api_url)}</code></div>`
    : "";
  box.classList.remove("hidden");
  box.innerHTML = `
    <div class="flex flex-wrap items-center gap-x-3 gap-y-1">${parts.join("")}</div>
    ${loginLine}
  `;
}

function populateBrandSelects() {
  const pm = window.stoveProvider;
  if (!pm || typeof pm.getBrands !== "function") return;
  const brands = pm.getBrands();
  for (const id of ["onb-brand", "onb-srv-brand", "cfg-agua-brand"]) {
    const sel = document.getElementById(id);
    if (!sel) continue;
    const prev = sel.value;
    sel.innerHTML = brands
      .map((b) => `<option value="${escapeHtml(b.id)}">${escapeHtml(b.name || b.label || b.id)}</option>`)
      .join("");
    if (prev && brands.some((b) => b.id === prev)) {
      sel.value = prev;
    } else if (pm.prefs?.agua_brand && brands.some((b) => b.id === pm.prefs.agua_brand)) {
      sel.value = pm.prefs.agua_brand;
    } else if (brands.some((b) => b.id === "nobis")) {
      sel.value = "nobis";
    }
  }
  onOnboardingBrandChange();
  onOnboardingSrvBrandChange();
  onSettingsBrandChange();
}

function onOnboardingSrvCommChange() {
  const mode = document.getElementById("onb-srv-comm-mode")?.value || "agua_cloud";
  const isAgua = mode === "agua_cloud";
  const brandWrap = document.getElementById("onb-srv-brand-wrap");
  const aguaBox = document.getElementById("onb-srv-agua-fields");
  const gwBox = document.getElementById("onb-srv-gw-fields");
  if (brandWrap) brandWrap.classList.toggle("hidden", !isAgua);
  if (aguaBox) aguaBox.classList.toggle("hidden", !isAgua);
  if (gwBox) gwBox.classList.toggle("hidden", isAgua);
}

function onOnboardingSrvBrandChange() {
  const sel = document.getElementById("onb-srv-brand");
  const hopperInp = document.getElementById("onb-srv-hopper");
  if (!sel || !hopperInp) return;
  const preset = window.stoveProvider?.getBrandPreset?.(sel.value);
  if (preset && !hopperInp.dataset.userEdited && !hopperInp.value) {
    hopperInp.value = String(preset.default_hopper_kg || 35);
  }
}

function onOnboardingBrandChange() {
  const sel = document.getElementById("onb-brand");
  const customBox = document.getElementById("onb-custom-brand-fields");
  const hopperInp = document.getElementById("onb-hopper");
  if (!sel) return;
  const isCustom = sel.value === "custom";
  if (customBox) customBox.classList.toggle("hidden", !isCustom);
  _renderBrandApiPreview("onb-brand-api-preview", sel.value);
  const preset = window.stoveProvider?.getBrandPreset?.(sel.value);
  if (preset && hopperInp && !hopperInp.dataset.userEdited) {
    hopperInp.value = String(preset.default_hopper_kg || 30);
  }
}

function onSettingsBrandChange() {
  const sel = document.getElementById("cfg-agua-brand");
  const customBox = document.getElementById("cfg-custom-brand-box");
  if (!sel) return;
  const isCustom = sel.value === "custom";
  if (customBox) customBox.classList.toggle("hidden", !isCustom);
  _renderBrandApiPreview("cfg-brand-api-preview", sel.value);
  if (!isCustom) {
    const preset = window.stoveProvider?.getBrandPreset?.(sel.value) || {};
    const apiUrlEl = document.getElementById("cfg-agua-api-url");
    if (apiUrlEl) apiUrlEl.value = preset.api_url || "";
    const custEl = document.getElementById("cfg-agua-customer-code");
    if (custEl) custEl.value = preset.customer_code || "";
    const brandIdEl = document.getElementById("cfg-agua-brand-id");
    if (brandIdEl) brandIdEl.value = preset.brand_id || "1";
    const loginUrlEl = document.getElementById("cfg-agua-login-api-url");
    if (loginUrlEl) loginUrlEl.value = preset.login_api_url || "";
    const brandHdrEl = document.getElementById("cfg-agua-brand-header");
    if (brandHdrEl) brandHdrEl.value = preset.brand || "";
  }
}

function populatePlusAndBrandSettings(s) {
  const pm = window.stoveProvider;
  const prefs = pm?.prefs || {};
  const src = { ...prefs, ...(s || {}) };

  const brandSel = document.getElementById("cfg-agua-brand");
  if (brandSel && brandSel.options.length === 0) {
    populateBrandSelects();
  }
  if (brandSel && src.agua_brand) brandSel.value = src.agua_brand;
  const apiUrlEl = document.getElementById("cfg-agua-api-url");
  if (apiUrlEl && src.agua_api_url !== undefined) apiUrlEl.value = src.agua_api_url || "";
  const custEl = document.getElementById("cfg-agua-customer-code");
  if (custEl && src.agua_customer_code !== undefined) custEl.value = src.agua_customer_code || "";
  const brandIdEl = document.getElementById("cfg-agua-brand-id");
  if (brandIdEl && src.agua_brand_id !== undefined) brandIdEl.value = src.agua_brand_id || "";
  const loginUrlEl = document.getElementById("cfg-agua-login-api-url");
  if (loginUrlEl && src.agua_login_api_url !== undefined) loginUrlEl.value = src.agua_login_api_url || "";
  const brandHdrEl = document.getElementById("cfg-agua-brand-header");
  if (brandHdrEl && src.agua_brand_header !== undefined) brandHdrEl.value = src.agua_brand_header || "";
  const hopEl = document.getElementById("cfg-hopper-capacity");
  if (hopEl && src.hopper_capacity_kg !== undefined) hopEl.value = src.hopper_capacity_kg || "";

  const appModeEl = document.getElementById("cfg-app-mode");
  if (appModeEl) appModeEl.value = prefs.app_mode || (pm?.isContainerActive?.() ? "container" : "standalone");
  const plusUrlEl = document.getElementById("cfg-plus-url");
  if (plusUrlEl && prefs.container_url !== undefined) plusUrlEl.value = prefs.container_url || "";
  const plusTokEl = document.getElementById("cfg-plus-token");
  if (plusTokEl && prefs.container_api_token) plusTokEl.value = "********";
  const plusFbEl = document.getElementById("cfg-plus-fallback");
  if (plusFbEl) plusFbEl.checked = prefs.fallback_to_cloud !== "0";
  const demoProfEl = document.getElementById("cfg-demo-profile");
  if (demoProfEl && prefs.demo_profile) demoProfEl.value = prefs.demo_profile;

  onSettingsBrandChange();
}

function _prefillOnboardingContainerFields() {
  const s = (typeof currentSettings === "object" && currentSettings) ? currentSettings : {};
  const commSel = document.getElementById("onb-srv-comm-mode");
  if (commSel && (s.comm_mode === "agua_cloud" || s.comm_mode === "local_gateway")) {
    commSel.value = s.comm_mode;
  }
  const brandSel = document.getElementById("onb-srv-brand");
  if (brandSel && s.agua_brand) brandSel.value = s.agua_brand;
  const emailEl = document.getElementById("onb-srv-email");
  if (emailEl && s.agua_email) emailEl.value = s.agua_email;
  const gwEl = document.getElementById("onb-srv-gw-url");
  if (gwEl && s.local_gateway_url) gwEl.value = s.local_gateway_url;
  const hopEl = document.getElementById("onb-srv-hopper");
  if (hopEl) hopEl.value = s.hopper_capacity_kg || "";
  const bagsEl = document.getElementById("onb-srv-bags");
  if (bagsEl) bagsEl.value = (s.pellet_bags_stock && s.pellet_bags_stock !== "0") ? s.pellet_bags_stock : "";
  const priceEl = document.getElementById("onb-srv-bag-price");
  if (priceEl) priceEl.value = s.pellet_bag_price_eur || "";
  const sxEl = document.getElementById("onb-srv-duct-sx");
  if (sxEl) sxEl.value = s.duct_left_name || "SX";
  const dxEl = document.getElementById("onb-srv-duct-dx");
  if (dxEl) dxEl.value = s.duct_right_name || "DX";
  const cityEl = document.getElementById("onb-srv-city");
  if (cityEl) cityEl.value = s.weather_city || "";
  const latEl = document.getElementById("onb-srv-lat");
  if (latEl) latEl.value = s.weather_lat || "";
  const lonEl = document.getElementById("onb-srv-lon");
  if (lonEl) lonEl.value = s.weather_lon || "";
  onOnboardingSrvCommChange();
  onOnboardingSrvBrandChange();
}

function openOnboardingModal(required = false) {
  populateBrandSelects();
  const isServed = Boolean(window.stoveProvider?.isServedByContainer?.());
  const modal = document.getElementById("onboarding-modal");
  const closeBtn = document.getElementById("onboarding-close-btn");
  const tabsApp = document.getElementById("onb-mode-tabs-app");
  const tabsSrv = document.getElementById("onb-mode-tabs-server");
  const demoProfWrap = document.getElementById("onb-demo-profile-wrap");
  const demoDesc = document.getElementById("onb-demo-desc");
  const subEl = document.getElementById("onb-header-subtitle");

  if (tabsApp) tabsApp.classList.toggle("hidden", isServed);
  if (tabsSrv) tabsSrv.classList.toggle("hidden", !isServed);
  if (demoProfWrap) demoProfWrap.classList.toggle("hidden", isServed);
  if (demoDesc) {
    demoDesc.textContent = isServed
      ? "Bascule instantanément le conteneur sur le jumeau thermique 2R2C simulé (30 jours d'historique, graphiques, Pellets, Copilote et Matter) sans matériel."
      : "Explorez Stove Cockpit avec un poêle virtuel interactif (consignes, puissance, souffleries, alarme, chrono) sans aucun compte Cloud ni matériel réel.";
  }
  if (subEl) {
    subEl.textContent = isServed
      ? "Initialisez les paramètres de votre conteneur ou lancez le Mode Démo simulé en 1 clic"
      : "Choisissez votre mode de connexion pour piloter votre poêle Micronova / Agua IOT";
  }

  if (modal) modal.classList.remove("hidden");
  if (closeBtn) closeBtn.classList.toggle("hidden", Boolean(required));

  if (isServed) {
    _prefillOnboardingContainerFields();
    selectOnboardingMode("container-init");
  } else {
    selectOnboardingMode("cloud");
  }
}

function closeOnboardingModal() {
  const modal = document.getElementById("onboarding-modal");
  if (modal) modal.classList.add("hidden");
}

function selectOnboardingMode(tab) {
  const panels = ["cloud", "container", "demo", "container-init"];
  for (const p of panels) {
    const panel = document.getElementById(`onb-panel-${p}`);
    if (panel) panel.classList.toggle("hidden", p !== tab);
  }
  const btnMap = {
    cloud: "onb-tab-cloud",
    container: "onb-tab-container",
    demo: window.stoveProvider?.isServedByContainer?.() ? "onb-tab-srv-demo" : "onb-tab-demo",
    "container-init": "onb-tab-container-init",
  };
  for (const [key, btnId] of Object.entries(btnMap)) {
    const btn = document.getElementById(btnId);
    if (!btn) continue;
    const active = key === tab;
    btn.className = active
      ? "p-3 rounded-xl border-2 border-orange-500 bg-orange-950/30 text-left space-y-1 transition cursor-pointer"
      : "p-3 rounded-xl border border-slate-700 bg-slate-950/60 hover:border-slate-500 text-left space-y-1 transition cursor-pointer";
  }
  const otherDemoBtn = document.getElementById(
    window.stoveProvider?.isServedByContainer?.() ? "onb-tab-demo" : "onb-tab-srv-demo"
  );
  if (otherDemoBtn) {
    otherDemoBtn.className = "p-3 rounded-xl border border-slate-700 bg-slate-950/60 hover:border-slate-500 text-left space-y-1 transition cursor-pointer";
  }
}

function _buildOnboardingCloudConfig() {
  const brand = document.getElementById("onb-brand")?.value || "nobis";
  const preset = window.stoveProvider?.getBrandPreset?.(brand) || {};
  const isCustom = brand === "custom";
  const city = document.getElementById("onb-cloud-city")?.value?.trim() || "";
  const lat = document.getElementById("onb-cloud-lat")?.value?.trim() || "";
  const lon = document.getElementById("onb-cloud-lon")?.value?.trim() || "";
  const out = {
    agua_brand: brand,
    agua_api_url: isCustom ? (document.getElementById("onb-api-url")?.value?.trim() || "") : (preset.api_url || ""),
    agua_customer_code: isCustom ? (document.getElementById("onb-customer-code")?.value?.trim() || "") : (preset.customer_code || ""),
    agua_brand_id: preset.brand_id || "1",
    agua_brand_header: preset.brand || "",
    agua_login_api_url: preset.login_api_url || "",
    agua_email: document.getElementById("onb-email")?.value?.trim() || "",
    agua_password: document.getElementById("onb-password")?.value || "",
    hopper_capacity_kg: Number(document.getElementById("onb-hopper")?.value || preset.default_hopper_kg || 30),
  };
  if (city) out.weather_city = city;
  if (lat && lon) {
    out.weather_lat = lat;
    out.weather_lon = lon;
  }
  return out;
}

function _setBoxStatus(elId, text, ok) {
  const el = document.getElementById(elId);
  if (!el) return;
  el.classList.remove("hidden");
  el.className = ok
    ? "rounded-lg p-2.5 text-[11px] font-mono bg-emerald-950/60 border border-emerald-700 text-emerald-200"
    : "rounded-lg p-2.5 text-[11px] font-mono bg-rose-950/60 border border-rose-700 text-rose-200";
  el.textContent = text;
}

async function testOnboardingCloud() {
  const cfg = _buildOnboardingCloudConfig();
  if (!cfg.agua_email || !cfg.agua_password) {
    _setBoxStatus("onb-cloud-status", "Renseignez votre email et votre mot de passe.", false);
    return;
  }
  _setBoxStatus("onb-cloud-status", "Connexion au Cloud Agua IOT en cours...", true);
  try {
    const res = await window.stoveProvider.testCloudDirect(cfg);
    if (res.connected || res.token_ok) {
      const regCount = res.registers_count ?? res.registers_map_cached ?? 0;
      _setBoxStatus("onb-cloud-status", `✅ Connecté : ${res.stove_name || "Poêle détecté"} (${regCount} registres)`, true);
    } else {
      _setBoxStatus("onb-cloud-status", `❌ ${res.error || "Connexion impossible"}`, false);
    }
  } catch (e) {
    _setBoxStatus("onb-cloud-status", `❌ ${e.message}`, false);
  }
}

async function saveOnboardingCloud() {
  const cfg = _buildOnboardingCloudConfig();
  if (!cfg.agua_email || !cfg.agua_password) {
    _setBoxStatus("onb-cloud-status", "Email et mot de passe requis.", false);
    return;
  }
  await window.stoveProvider.saveSettings({
    app_mode: "standalone",
    comm_mode: "agua_cloud",
    ...cfg,
  });
  closeOnboardingModal();
  applyModeVisibility();
  if (typeof loadDashboard === "function") await loadDashboard();
  if (typeof initSSEStream === "function") initSSEStream();
  showToast("☁️ Mode Autonome activé !");
}

async function testOnboardingContainer() {
  const url = document.getElementById("onb-plus-url")?.value?.trim() || "";
  const token = document.getElementById("onb-plus-token")?.value?.trim() || "";
  if (!url) {
    _setBoxStatus("onb-container-status", "Entrez l'URL HTTP du conteneur (ex: http://192.168.1.50:8080).", false);
    return;
  }
  _setBoxStatus("onb-container-status", `Ping ${url}/health...`, true);
  const res = await window.stoveProvider.testContainerConnection(url, token);
  if (res.ok) {
    _setBoxStatus("onb-container-status", `✅ Conteneur en ligne (${res.data?.version || "Stove Cockpit"})`, true);
  } else {
    _setBoxStatus("onb-container-status", `❌ Conteneur inaccessible (${res.error || `HTTP ${res.status || "KO"}`})`, false);
  }
}

let lastScannedSyncTicket = "";
let pairingQrCountdownTimer = null;
let qrScannerStream = null;
let qrScannerAnimFrame = null;
let qrScannerTargetContext = "settings";

function _syncPrefsToSettingsDom() {
  const pm = window.stoveProvider;
  if (!pm) return;
  const pub = pm.getPublicSettings ? pm.getPublicSettings() : (pm.prefs || {});
  if (typeof currentSettings !== "undefined" && currentSettings && typeof currentSettings === "object") {
    Object.assign(currentSettings, {
      weather_city: pub.weather_city ?? currentSettings.weather_city,
      weather_lat: pub.weather_lat ?? currentSettings.weather_lat,
      weather_lon: pub.weather_lon ?? currentSettings.weather_lon,
      agua_brand: pub.agua_brand ?? currentSettings.agua_brand,
      agua_email: pub.agua_email ?? currentSettings.agua_email,
      hopper_capacity_kg: pub.hopper_capacity_kg ?? currentSettings.hopper_capacity_kg,
    });
  }
  const cityEl = document.getElementById("cfg-city");
  if (cityEl && pub.weather_city !== undefined) cityEl.value = pub.weather_city || "";
  const latEl = document.getElementById("cfg-lat");
  if (latEl && pub.weather_lat !== undefined) latEl.value = pub.weather_lat || "";
  const lonEl = document.getElementById("cfg-lon");
  if (lonEl && pub.weather_lon !== undefined) lonEl.value = pub.weather_lon || "";
  const emailEl = document.getElementById("cfg-email");
  if (emailEl && pub.agua_email !== undefined) emailEl.value = pub.agua_email || "";
  if (typeof populatePlusAndBrandSettings === "function") populatePlusAndBrandSettings(currentSettings);
  if (typeof updateSettingsAccordionSummaries === "function") updateSettingsAccordionSummaries();
}

async function saveOnboardingContainer() {
  const urlInput = document.getElementById("onb-plus-url");
  const url = _normalizeContainerHttpUrl(urlInput?.value);
  if (urlInput && url) urlInput.value = url;
  const token = document.getElementById("onb-plus-token")?.value?.trim() || "";
  const fb = document.getElementById("onb-plus-fallback")?.checked ? "1" : "0";
  if (!url) {
    _setBoxStatus("onb-container-status", "URL HTTP du conteneur requise.", false);
    return;
  }
  if (typeof isSettingsFormDirty !== "undefined") isSettingsFormDirty = false;
  await window.stoveProvider.saveSettings({
    app_mode: "container",
    container_url: url,
    container_api_token: token,
    fallback_to_cloud: fb,
  });

  const activeMode = window.stoveProvider.getMode();
  if (activeMode !== "container") {
    applyModeVisibility();
    _setBoxStatus("onb-container-status", `❌ Conteneur injoignable sur ${url} (vérifiez IP, port, token API ou Wi-Fi local).`, false);
    showToast("Conteneur injoignable : Mode « + » non activé.", true);
    return;
  }

  try {
    const syncRes = await window.stoveProvider.syncCloudAndWeatherBidirectional({
      url,
      token,
      syncTicket: lastScannedSyncTicket,
    });
    lastScannedSyncTicket = "";
    if (syncRes?.pushedCloud || syncRes?.pushedWeather) {
      showToast("🔐 Paramètres Cloud & Météo transférés vers le conteneur !");
    } else if (syncRes?.pulledCloud || syncRes?.pulledWeather) {
      showToast("🔐 Paramètres Cloud & Météo transférés vers le téléphone !");
    }
  } catch (e) {
    lastScannedSyncTicket = "";
    showToast("Appairé, mais transfert Cloud & Météo incomplet : " + e.message, true);
  }
  _syncPrefsToSettingsDom();

  closeOnboardingModal();
  applyModeVisibility();
  if (typeof loadDashboard === "function") await loadDashboard();
  if (typeof initSSEStream === "function") initSSEStream();
  try { if (typeof refreshMatterStatus === "function") refreshMatterStatus(false); } catch { }
  try { if (typeof loadStorageStatus === "function") loadStorageStatus(); } catch { }
  try { if (typeof loadUpdateStatus === "function") loadUpdateStatus(); } catch { }
  showToast("✨ Mode « + » activé !");
}

async function locateOnboardingWeather(prefix = "srv") {
  const latEl = document.getElementById(`onb-${prefix}-lat`);
  const lonEl = document.getElementById(`onb-${prefix}-lon`);
  const cityEl = document.getElementById(`onb-${prefix}-city`);
  const statusId = prefix === "srv" ? "onb-srv-status" : "onb-cloud-status";
  try {
    let coords;
    if (window.stoveProvider && typeof window.stoveProvider.getCurrentPosition === "function") {
      coords = await window.stoveProvider.getCurrentPosition();
    } else if (navigator.geolocation) {
      const pos = await new Promise((resolve, reject) => {
        navigator.geolocation.getCurrentPosition(resolve, reject, { enableHighAccuracy: false, timeout: 10000, maximumAge: 300000 });
      });
      coords = { lat: pos.coords.latitude, lon: pos.coords.longitude, source: "gps" };
    } else {
      _setBoxStatus(statusId, "❌ Géolocalisation indisponible : saisissez votre ville et cliquez sur 🔍.", false);
      return;
    }
    const lat = Number(coords.lat);
    const lon = Number(coords.lon);
    if (latEl) latEl.value = lat.toFixed(4);
    if (lonEl) lonEl.value = lon.toFixed(4);
    let resolvedCity = String(coords.city || "").trim();
    if (window.stoveProvider && typeof window.stoveProvider.reverseGeocode === "function") {
      try {
        const rev = await window.stoveProvider.reverseGeocode(lat, lon);
        if (rev?.city) resolvedCity = rev.city;
      } catch { /* ignore */ }
    }
    if (resolvedCity && cityEl) cityEl.value = resolvedCity;
    _setBoxStatus(statusId, `📍 Position détectée : ${resolvedCity || `${lat.toFixed(4)}, ${lon.toFixed(4)}`}`, true);
  } catch (e) {
    _setBoxStatus(statusId, `❌ Géolocalisation refusée (${e?.message || "saisissez votre ville puis 🔍"}).`, false);
  }
}

async function searchOnboardingCity(prefix = "srv") {
  const cityEl = document.getElementById(`onb-${prefix}-city`);
  const latEl = document.getElementById(`onb-${prefix}-lat`);
  const lonEl = document.getElementById(`onb-${prefix}-lon`);
  const statusId = prefix === "srv" ? "onb-srv-status" : "onb-cloud-status";
  const q = String(cityEl?.value || "").trim();
  if (q.length < 2) {
    _setBoxStatus(statusId, "Saisissez au moins 2 caractères pour rechercher votre ville.", false);
    return;
  }
  try {
    const resp = await fetch(`https://geocoding-api.open-meteo.com/v1/search?name=${encodeURIComponent(q)}&count=1&language=fr&format=json`);
    const data = await resp.json();
    const hit = Array.isArray(data?.results) ? data.results[0] : null;
    if (!hit) {
      _setBoxStatus(statusId, `❌ Ville introuvable pour « ${q} ».`, false);
      return;
    }
    const label = [hit.name, hit.admin1].filter(Boolean).join(", ");
    if (cityEl) cityEl.value = label;
    if (latEl) latEl.value = Number(hit.latitude).toFixed(4);
    if (lonEl) lonEl.value = Number(hit.longitude).toFixed(4);
    _setBoxStatus(statusId, `✅ Ville résolue : ${label} (${Number(hit.latitude).toFixed(4)}, ${Number(hit.longitude).toFixed(4)})`, true);
  } catch (e) {
    _setBoxStatus(statusId, `❌ Recherche ville impossible : ${e?.message || "réseau"}`, false);
  }
}

function _buildOnboardingSrvPayload() {
  const commMode = document.getElementById("onb-srv-comm-mode")?.value || "agua_cloud";
  const brand = document.getElementById("onb-srv-brand")?.value || "nobis";
  const preset = window.stoveProvider?.getBrandPreset?.(brand) || {};
  const hopperRaw = document.getElementById("onb-srv-hopper")?.value?.trim();
  const hopper = hopperRaw ? hopperRaw : String(preset.default_hopper_kg || 35);
  const bags = document.getElementById("onb-srv-bags")?.value?.trim() || "0";
  const price = document.getElementById("onb-srv-bag-price")?.value?.trim() || "";
  const sx = document.getElementById("onb-srv-duct-sx")?.value?.trim() || "SX";
  const dx = document.getElementById("onb-srv-duct-dx")?.value?.trim() || "DX";
  const city = document.getElementById("onb-srv-city")?.value?.trim() || "";
  const lat = document.getElementById("onb-srv-lat")?.value?.trim() || "";
  const lon = document.getElementById("onb-srv-lon")?.value?.trim() || "";

  const payload = {
    setup_completed: "1",
    comm_mode: commMode,
    hopper_capacity_kg: hopper,
    pellet_bags_stock: bags,
    pellet_bag_price_eur: price,
    duct_left_name: sx.slice(0, 20),
    duct_right_name: dx.slice(0, 20),
    weather_city: city,
    weather_lat: lat,
    weather_lon: lon,
  };
  if (commMode === "agua_cloud") {
    payload.agua_brand = brand;
    payload.agua_api_url = preset.api_url || "";
    payload.agua_customer_code = preset.customer_code || "";
    payload.agua_brand_id = preset.brand_id || "1";
    payload.agua_brand_header = preset.brand || "";
    payload.agua_login_api_url = preset.login_api_url || "";
    payload.agua_email = document.getElementById("onb-srv-email")?.value?.trim() || "";
    const pwd = document.getElementById("onb-srv-password")?.value || "";
    if (pwd) payload.agua_password = pwd;
  } else {
    payload.local_gateway_url = document.getElementById("onb-srv-gw-url")?.value?.trim() || "";
  }
  return payload;
}

async function testOnboardingContainerInit() {
  const p = _buildOnboardingSrvPayload();
  if (p.comm_mode === "agua_cloud" && (!p.agua_email || !p.agua_password)) {
    _setBoxStatus("onb-srv-status", "Renseignez votre email et mot de passe Cloud Agua IOT pour tester.", false);
    return;
  }
  if (p.comm_mode === "local_gateway" && !p.local_gateway_url) {
    _setBoxStatus("onb-srv-status", "Renseignez l'URL HTTP de votre passerelle ESP32.", false);
    return;
  }
  _setBoxStatus("onb-srv-status", "Test de communication conteneur en cours...", true);
  try {
    const res = await window.stoveProvider.testConnection(p);
    if (res?.status === "ok") {
      _setBoxStatus("onb-srv-status", `✅ Liaison opérationnelle (${res.mode})`, true);
    } else {
      const detailsTxt = typeof res?.details === "string"
        ? res.details
        : (res?.details ? (res.details.message || res.details.error || JSON.stringify(res.details)) : "Échec du test");
      _setBoxStatus("onb-srv-status", `❌ ${detailsTxt}`, false);
    }
  } catch (e) {
    const msg = typeof e?.message === "string" && e.message !== "[object Object]"
      ? e.message
      : "Erreur lors du test de liaison";
    _setBoxStatus("onb-srv-status", `❌ ${msg}`, false);
  }
}

async function saveOnboardingContainerInit() {
  const payload = _buildOnboardingSrvPayload();
  if (payload.comm_mode === "agua_cloud" && !payload.agua_email) {
    _setBoxStatus("onb-srv-status", "Email Cloud Agua IOT requis (ou passez en Mode Démo).", false);
    return;
  }
  if (payload.comm_mode === "local_gateway" && !payload.local_gateway_url) {
    _setBoxStatus("onb-srv-status", "URL HTTP de la passerelle ESP32 requise (ou passez en Mode Démo).", false);
    return;
  }
  try {
    await window.stoveProvider.saveSettings(payload);
    const applySp = Boolean(document.getElementById("onb-srv-apply-sp")?.checked);
    const spVal = Number(document.getElementById("onb-srv-setpoint")?.value || 20);
    if (applySp && spVal >= 7 && spVal <= 35) {
      await window.stoveProvider.sendCommand("temp_amb_setpoint", spVal, 33122).catch(() => {});
    }
    closeOnboardingModal();
    applyModeVisibility();
    if (typeof loadDashboard === "function") await loadDashboard();
    if (typeof initSSEStream === "function") initSSEStream();
    showToast("🚀 Conteneur initialisé et prêt !");
  } catch (e) {
    _setBoxStatus("onb-srv-status", `❌ ${e?.message || "Échec de l'enregistrement"}`, false);
  }
}

async function activateOnboardingDemo() {
  if (window.stoveProvider?.isServedByContainer?.()) {
    try {
      await window.stoveProvider.saveSettings({
        setup_completed: "1",
        comm_mode: "simulation",
        hopper_capacity_kg: "35",
        pellet_bags_stock: "40",
        pellet_bag_price_eur: "5.20",
        weather_city: "Paris (Démo)",
        weather_lat: "48.8566",
        weather_lon: "2.3522",
      });
      closeOnboardingModal();
      applyModeVisibility();
      if (typeof loadDashboard === "function") await loadDashboard();
      if (typeof initSSEStream === "function") initSSEStream();
      showToast("🧪 Mode Démo (Simulation 2R2C 30j) activé !");
    } catch (e) {
      _setBoxStatus("onb-srv-status", `❌ ${e?.message || "Impossible d'activer la simulation"}`, false);
      showToast("Erreur activation Mode Démo : " + (e?.message || ""), true);
    }
    return;
  }
  const profile = document.getElementById("onb-demo-profile")?.value || "nobis_2ducts";
  await window.stoveProvider.saveSettings({
    app_mode: "demo",
    demo_profile: profile,
  });
  closeOnboardingModal();
  applyModeVisibility();
  if (typeof loadDashboard === "function") await loadDashboard();
  if (typeof initSSEStream === "function") initSSEStream();
  showToast("🧪 Mode Démo activé !");
}

function openPlusSettingsShortcut() {
  if (typeof switchTab === "function") switchTab("tab-installer");
  if (window.stoveProvider?.isServedByContainer?.()) {
    if (typeof toggleSettingsAccordion === "function") toggleSettingsAccordion("pairing", true);
    loadPairingInfo();
    return;
  }
  if (typeof toggleSettingsAccordion === "function") toggleSettingsAccordion("plus", true);
}

function openOnboardingContainerScannerShortcut() {
  openOnboardingModal(false);
  selectOnboardingMode("container");
  startPairingQrScan("onboarding");
}

async function testPlusContainerFromSettings() {
  const url = document.getElementById("cfg-plus-url")?.value?.trim() || "";
  let token = document.getElementById("cfg-plus-token")?.value?.trim() || "";
  if (token === "********") token = window.stoveProvider?.prefs?.container_api_token || "";
  _setBoxStatus("cfg-plus-diag", `Ping ${url || window.location.origin}/health...`, true);
  const res = await window.stoveProvider.testContainerConnection(url, token);
  if (res.ok) {
    _setBoxStatus("cfg-plus-diag", `✅ Conteneur joignable (v${res.data?.version || "?"})`, true);
  } else {
    _setBoxStatus("cfg-plus-diag", `❌ Échec (${res.error || `HTTP ${res.status || "KO"}`})`, false);
  }
}

async function savePlusModeSettings() {
  const appMode = document.getElementById("cfg-app-mode")?.value || "standalone";
  const urlInput = document.getElementById("cfg-plus-url");
  const url = _normalizeContainerHttpUrl(urlInput?.value);
  if (urlInput && url) urlInput.value = url;
  const token = document.getElementById("cfg-plus-token")?.value?.trim() || "";
  const fb = document.getElementById("cfg-plus-fallback")?.checked ? "1" : "0";
  const demoProfile = document.getElementById("cfg-demo-profile")?.value || "nobis_2ducts";

  if (appMode === "container" && !url && !window.stoveProvider?.isServedByContainer?.()) {
    _setBoxStatus("cfg-plus-diag", "❌ Renseignez l'URL HTTP du conteneur (ex: http://192.168.1.50:8080).", false);
    showToast("URL HTTP du conteneur requise.", true);
    return;
  }

  const patch = {
    app_mode: appMode,
    container_url: url,
    fallback_to_cloud: fb,
    demo_profile: demoProfile,
  };
  if (token && token !== "********") {
    patch.container_api_token = token;
  }
  if (typeof isSettingsFormDirty !== "undefined") isSettingsFormDirty = false;
  await window.stoveProvider.saveSettings(patch);
  const activeMode = window.stoveProvider.getMode();
  applyModeVisibility();

  if (appMode === "container" && activeMode !== "container") {
    _setBoxStatus("cfg-plus-diag", `❌ Conteneur inaccessible à ${url} — mode actif : ${activeMode}.`, false);
    if (typeof loadDashboard === "function") await loadDashboard();
    if (typeof initSSEStream === "function") initSSEStream();
    showToast(`❌ Conteneur inaccessible : mode ${activeMode} actif.`, true);
    return;
  }

  if (window.stoveProvider.isContainerActive()) {
    _setBoxStatus("cfg-plus-diag", `✅ Mode « + » actif (${url || window.location.origin})`, true);
    try {
      const syncRes = await window.stoveProvider.syncCloudAndWeatherBidirectional({
        url,
        token: token && token !== "********" ? token : undefined,
        syncTicket: lastScannedSyncTicket,
      });
      lastScannedSyncTicket = "";
      if (syncRes?.pushedCloud || syncRes?.pushedWeather) {
        _setBoxStatus("cfg-cloud-sync-status", "✅ Paramètres Cloud & Météo transférés vers le conteneur.", true);
      } else if (syncRes?.pulledCloud || syncRes?.pulledWeather) {
        _setBoxStatus("cfg-cloud-sync-status", "✅ Paramètres Cloud & Météo transférés vers le téléphone.", true);
      }
    } catch {
      lastScannedSyncTicket = "";
    }
    _syncPrefsToSettingsDom();
  }
  if (typeof loadDashboard === "function") await loadDashboard();
  if (typeof initSSEStream === "function") initSSEStream();
  if (window.stoveProvider.isContainerActive()) {
    try { if (typeof refreshMatterStatus === "function") refreshMatterStatus(false); } catch { }
    try { if (typeof loadStorageStatus === "function") loadStorageStatus(); } catch { }
    try { if (typeof loadUpdateStatus === "function") loadUpdateStatus(); } catch { }
    if (window.stoveProvider.isServedByContainer()) {
      loadPairingInfo();
    }
  }
  showToast(`✅ Mode mis à jour : ${window.stoveProvider.getMode()}`);
}

async function _renderPairingQrCode(url, token, syncTicket = "") {
  const qrBox = document.getElementById("pairing-qr-svg");
  if (!qrBox || !url || !token || !window.StoveCore?.renderQrSvg) return;
  try {
    const payload = window.StoveCore.buildPairingQrPayload({ url, token, syncTicket });
    qrBox.innerHTML = await window.StoveCore.renderQrSvg(payload);
  } catch (e) {
    qrBox.textContent = "QR indisponible";
  }
}

function refreshPairingQrFromInputs() {
  const url = document.getElementById("pairing-url-hint")?.value?.trim() || "";
  const token = document.getElementById("pairing-api-token")?.value?.trim() || "";
  if (pairingQrCountdownTimer) {
    clearInterval(pairingQrCountdownTimer);
    pairingQrCountdownTimer = null;
  }
  const badge = document.getElementById("pairing-qr-badge");
  if (badge) {
    badge.textContent = "🔗 Appairage standard";
    badge.className = "text-[10px] font-semibold px-2.5 py-0.5 rounded-full bg-indigo-950/80 text-indigo-300 border border-indigo-700/60 text-center";
  }
  _renderPairingQrCode(url, token);
}

/** Charge les informations d'appairage mobile depuis le conteneur Mode « + ». */
async function loadPairingInfo() {
  if (!window.stoveProvider?.isServedByContainer?.()) return;
  try {
    const info = await window.stoveProvider.getPairingInfo();
    const urlEl = document.getElementById("pairing-url-hint");
    const tokEl = document.getElementById("pairing-api-token");
    const sumEl = document.getElementById("acc-sum-pairing");
    const cloudBtn = document.getElementById("btn-pairing-cloud-qr");
    const token = info.api_token || info.container_api_token || "";
    const url = info.url || info.suggested_http_url || window.location.origin;
    if (urlEl) urlEl.value = url;
    if (tokEl) tokEl.value = token;
    if (sumEl) sumEl.textContent = token ? "QR Code & Token API • Réseau local" : "Token non généré";
    if (cloudBtn) cloudBtn.classList.remove("hidden");
    refreshPairingQrFromInputs();
  } catch (e) {
    console.warn("[Pairing] Chargement impossible:", e);
  }
}

/** Génère un QR Code temporaire (5 min) incluant un ticket AES-256-GCM pour transférer les identifiants Cloud. */
async function generateCloudSyncPairingQr() {
  if (!window.stoveProvider?.isServedByContainer?.()) return;
  try {
    const res = await window.stoveProvider.createCloudSyncTicket();
    const urlInput = document.getElementById("pairing-url-hint")?.value?.trim();
    const effectiveUrl = urlInput || res.url || window.location.origin;
    const token = res.api_token || document.getElementById("pairing-api-token")?.value?.trim() || "";
    const syncTicket = res.sync_ticket || "";
    await _renderPairingQrCode(effectiveUrl, token, syncTicket);

    let remaining = Number(res.expires_in || 300);
    const badge = document.getElementById("pairing-qr-badge");
    if (pairingQrCountdownTimer) clearInterval(pairingQrCountdownTimer);
    const updateBadge = () => {
      if (!badge) return;
      if (remaining <= 0) {
        clearInterval(pairingQrCountdownTimer);
        pairingQrCountdownTimer = null;
        refreshPairingQrFromInputs();
        return;
      }
      const m = Math.floor(remaining / 60);
      const s = String(remaining % 60).padStart(2, "0");
      badge.textContent = `🔐 Appairage + Cloud (${m}:${s})`;
      badge.className = "text-[10px] font-semibold px-2.5 py-0.5 rounded-full bg-emerald-950/80 text-emerald-300 border border-emerald-700/60 text-center";
      remaining -= 1;
    };
    updateBadge();
    pairingQrCountdownTimer = setInterval(updateBadge, 1000);
    showToast("🔐 QR Code avec transfert Cloud chiffré prêt (valable 5 min) !");
  } catch (e) {
    showToast("Erreur génération QR sécurisé : " + e.message, true);
  }
}

/** Régénère le jeton X-API-Key du conteneur compagnon. */
async function rotateContainerPairingToken() {
  if (!window.stoveProvider?.isServedByContainer?.()) return;
  try {
    const res = await window.stoveProvider.rotatePairingToken();
    const tokEl = document.getElementById("pairing-api-token");
    const newTok = res.api_token || res.container_api_token || "";
    if (tokEl && newTok) tokEl.value = newTok;
    refreshPairingQrFromInputs();
    showToast("🔄 Nouveau Token API généré ! Mettez à jour vos appareils mobiles.");
  } catch (e) {
    showToast("Erreur rotation token : " + e.message, true);
  }
}

function _resolveSettingsContainerInputs() {
  const url = document.getElementById("cfg-plus-url")?.value?.trim()
    || window.stoveProvider?.prefs?.container_url
    || "";
  let token = document.getElementById("cfg-plus-token")?.value?.trim() || "";
  if (!token || token === "********") {
    token = window.stoveProvider?.prefs?.container_api_token || "";
  }
  return { url, token };
}

async function _applyScannedPairingPayload(rawText, context) {
  const parsed = window.StoveCore.parsePairingQrPayload(rawText);
  lastScannedSyncTicket = parsed.syncTicket || "";

  if (context === "onboarding") {
    const u = document.getElementById("onb-plus-url");
    const t = document.getElementById("onb-plus-token");
    if (u) u.value = parsed.url;
    if (t) t.value = parsed.token;
    await testOnboardingContainer();
    return;
  }

  const u = document.getElementById("cfg-plus-url");
  const t = document.getElementById("cfg-plus-token");
  const m = document.getElementById("cfg-app-mode");
  if (u) u.value = parsed.url;
  if (t) t.value = parsed.token;
  if (m) m.value = "container";
  await testPlusContainerFromSettings();

  if (lastScannedSyncTicket) {
    try {
      _setBoxStatus("cfg-cloud-sync-status", "🔐 Synchronisation chiffrée Cloud & Météo en cours...", true);
      const syncRes = await window.stoveProvider.syncCloudAndWeatherBidirectional({
        url: parsed.url,
        token: parsed.token,
        syncTicket: lastScannedSyncTicket,
      });
      lastScannedSyncTicket = "";
      if (syncRes?.pushedCloud || syncRes?.pushedWeather) {
        _setBoxStatus("cfg-cloud-sync-status", "✅ Paramètres Cloud & Météo transférés vers le conteneur !", true);
      } else if (syncRes?.pulledCloud || syncRes?.pulledWeather) {
        _setBoxStatus("cfg-cloud-sync-status", "✅ Paramètres Cloud & Météo importés localement !", true);
      } else {
        _setBoxStatus("cfg-cloud-sync-status", "✅ Cloud & Météo déjà synchronisés.", true);
      }
      _syncPrefsToSettingsDom();
      await savePlusModeSettings();
      if (typeof loadSettings === "function") await loadSettings();
      showToast("🔐 Appairage, Cloud & Météo synchronisés — Mode « + » activé !");
    } catch (e) {
      lastScannedSyncTicket = "";
      _setBoxStatus("cfg-cloud-sync-status", `❌ Synchronisation : ${e.message}`, false);
    }
  } else {
    await savePlusModeSettings();
  }
}

async function startPairingQrScan(context = "settings") {
  qrScannerTargetContext = context;
  if (window.StoveCore?.isNativeQrScannerAvailable?.()) {
    try {
      const raw = await window.StoveCore.scanNativeQr();
      if (raw) await _applyScannedPairingPayload(raw, context);
    } catch (e) {
      showToast("Scan QR annulé ou erreur : " + (e?.message || e), true);
    }
    return;
  }

  const modal = document.getElementById("qr-scanner-modal");
  const video = document.getElementById("qr-scanner-video");
  const canvas = document.getElementById("qr-scanner-canvas");
  const statusEl = document.getElementById("qr-scanner-status");
  if (!modal || !video || !canvas) return;

  modal.classList.remove("hidden");
  if (statusEl) statusEl.textContent = "Initialisation de la caméra...";

  if (!navigator.mediaDevices?.getUserMedia) {
    if (statusEl) statusEl.textContent = "Caméra Web indisponible (HTTPS ou fichier image requis). Utilisez « Importer une image QR » ci-dessous.";
    return;
  }

  try {
    video.playsInline = true;
    video.setAttribute("playsinline", "");
    qrScannerStream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" }, audio: false });
    video.srcObject = qrScannerStream;
    await video.play();
    if (statusEl) statusEl.textContent = "Caméra active — visez le QR Code du conteneur...";

    const detector = typeof BarcodeDetector !== "undefined" ? new BarcodeDetector({ formats: ["qr_code"] }) : null;
    const ctx = canvas.getContext("2d", { willReadFrequently: true });

    const tick = async () => {
      if (!qrScannerStream) return;
      try {
        let decoded = "";
        if (detector && video.readyState >= 2) {
          const hits = await detector.detect(video);
          if (hits && hits.length > 0 && hits[0].rawValue) decoded = hits[0].rawValue;
        }
        if (!decoded && video.videoWidth > 0 && video.videoHeight > 0 && ctx && window.StoveCore?.decodeQrFromRgba) {
          canvas.width = video.videoWidth;
          canvas.height = video.videoHeight;
          ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
          const imgData = ctx.getImageData(0, 0, canvas.width, canvas.height);
          decoded = window.StoveCore.decodeQrFromRgba(imgData.data, canvas.width, canvas.height) || "";
        }
        if (decoded) {
          closePairingQrScanner();
          await _applyScannedPairingPayload(decoded, qrScannerTargetContext);
          return;
        }
      } catch {
        // Continuer la boucle d'analyse vidéo
      }
      qrScannerAnimFrame = requestAnimationFrame(tick);
    };
    qrScannerAnimFrame = requestAnimationFrame(tick);
  } catch (e) {
    if (statusEl) statusEl.textContent = `Caméra non accessible (${e?.message || "permission refusée"}). Importez une capture QR ci-dessous.`;
  }
}

function closePairingQrScanner() {
  if (qrScannerAnimFrame) {
    cancelAnimationFrame(qrScannerAnimFrame);
    qrScannerAnimFrame = null;
  }
  if (qrScannerStream) {
    try {
      qrScannerStream.getTracks().forEach((t) => t.stop());
    } catch {
      // ignore
    }
    qrScannerStream = null;
  }
  const video = document.getElementById("qr-scanner-video");
  if (video) video.srcObject = null;
  const modal = document.getElementById("qr-scanner-modal");
  if (modal) modal.classList.add("hidden");
}

async function onPairingQrImageSelected(event) {
  const file = event?.target?.files?.[0];
  if (!file || !window.StoveCore?.decodeQrFromRgba) return;
  const statusEl = document.getElementById("qr-scanner-status");
  try {
    const bmp = await createImageBitmap(file);
    const canvas = document.getElementById("qr-scanner-canvas") || document.createElement("canvas");
    canvas.width = bmp.width;
    canvas.height = bmp.height;
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    ctx.drawImage(bmp, 0, 0);
    const imgData = ctx.getImageData(0, 0, bmp.width, bmp.height);
    const decoded = window.StoveCore.decodeQrFromRgba(imgData.data, bmp.width, bmp.height);
    if (!decoded) {
      if (statusEl) statusEl.textContent = "❌ Aucun QR Code détecté dans cette image.";
      return;
    }
    closePairingQrScanner();
    await _applyScannedPairingPayload(decoded, qrScannerTargetContext);
  } catch (e) {
    if (statusEl) statusEl.textContent = "❌ Erreur lecture image : " + e.message;
  } finally {
    if (event?.target) event.target.value = "";
  }
}

async function syncCloudCredentialsToContainerUI() {
  const { url, token } = _resolveSettingsContainerInputs();
  if (!url || !token) {
    _setBoxStatus("cfg-cloud-sync-status", "❌ Renseignez l'URL et le Token API du conteneur (ou scannez le QR Code).", false);
    return;
  }
  _setBoxStatus("cfg-cloud-sync-status", "🔐 Chiffrement AES-256-GCM et envoi Cloud & Météo vers le conteneur...", true);
  try {
    await window.stoveProvider.pushCloudCredentialsToContainer({
      url,
      token,
      syncTicket: lastScannedSyncTicket,
    });
    lastScannedSyncTicket = "";
    _setBoxStatus("cfg-cloud-sync-status", "✅ Paramètres Cloud & Météo envoyés au conteneur !", true);
    if (typeof loadDashboard === "function") await loadDashboard();
    showToast("🔐 Cloud & Météo synchronisés vers le conteneur !");
  } catch (e) {
    _setBoxStatus("cfg-cloud-sync-status", `❌ ${e.message}`, false);
  }
}

async function syncCloudCredentialsFromContainerUI() {
  const { url, token } = _resolveSettingsContainerInputs();
  if (!url || !token) {
    _setBoxStatus("cfg-cloud-sync-status", "❌ Renseignez l'URL et le Token API du conteneur (ou scannez le QR Code).", false);
    return;
  }
  _setBoxStatus("cfg-cloud-sync-status", "🔐 Récupération chiffrée Cloud & Météo depuis le conteneur...", true);
  try {
    await window.stoveProvider.pullCloudCredentialsFromContainer({
      url,
      token,
      syncTicket: lastScannedSyncTicket,
    });
    lastScannedSyncTicket = "";
    _setBoxStatus("cfg-cloud-sync-status", "✅ Paramètres Cloud & Météo récupérés dans l'application !", true);
    _syncPrefsToSettingsDom();
    if (typeof loadSettings === "function") await loadSettings();
    if (typeof loadDashboard === "function") await loadDashboard();
    showToast("🔐 Cloud & Météo importés depuis le conteneur !");
  } catch (e) {
    _setBoxStatus("cfg-cloud-sync-status", `❌ ${e.message}`, false);
  }
}

async function copyPairingField(inputId) {
  const el = document.getElementById(inputId);
  if (!el || !el.value) return;
  try {
    await navigator.clipboard.writeText(el.value);
    showToast("📋 Copié dans le presse-papier !");
  } catch {
    el.select();
    showToast("Sélectionné — utilisez Copier (Ctrl+C).");
  }
}
