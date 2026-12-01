// Orchestrateur unifié des providers : Mode Autonome (AguaDirect) / Mode « + » (Conteneur) / Repli Cloud / Démo.
import { App } from "@capacitor/app";
import { Capacitor } from "@capacitor/core";
import { Geolocation } from "@capacitor/geolocation";
import { Network } from "@capacitor/network";
import { decodeBufferToTelemetry } from "../micronova/register_engine.js";
import { loadAllPrefs, savePrefsPatch } from "../storage/secure_prefs.js";
import { AguaDirectProvider, getAllBrands, getBrandPreset } from "./agua_direct.js";
import { ContainerApiClient } from "./container_api.js";
import { DemoProvider } from "./demo_provider.js";
import { WeatherDirectClient } from "./weather_direct.js";
import { FRONTEND_VERSION, FRONTEND_VERSION_TAG, formatVersionTag, versionsDiffer } from "../version.js";
import { SYNCABLE_CLOUD_KEYS, decryptCredEnvelope, encryptCredEnvelope } from "../security/cred_envelope.js";

const GITHUB_APK_REPO = "malexxx/Stove-Cockpit";

function _formatApiError(errBody, status) {
  if (typeof errBody === "string" && errBody.trim()) return errBody.trim();
  const raw = errBody?.detail ?? errBody?.message ?? errBody?.error;
  if (Array.isArray(raw) && raw.length > 0) {
    const parts = raw
      .map((item) => {
        if (typeof item === "string") return item;
        if (item && typeof item === "object") {
          const msg = String(item.msg || item.message || "").trim();
          const loc = Array.isArray(item.loc) ? item.loc.slice(1).join(".") : "";
          if (msg) return loc ? `${loc}: ${msg}` : msg;
          return JSON.stringify(item);
        }
        return String(item || "");
      })
      .filter(Boolean);
    if (parts.length > 0) return parts.join(" ; ");
  }
  if (typeof raw === "string" && raw.trim()) return raw.trim();
  if (raw && typeof raw === "object") {
    return String(raw.msg || raw.message || JSON.stringify(raw));
  }
  return `HTTP ${status}`;
}

function _compareSemver(v1, v2) {
  const parse = (s) => {
    const m = String(s || "").trim().match(/^v?(\d+(?:\.\d+)*)/);
    return m ? m[1].split(".").map((n) => Number.parseInt(n, 10) || 0) : [0];
  };
  const a = parse(v1);
  const b = parse(v2);
  const maxLen = Math.max(a.length, b.length);
  for (let i = 0; i < maxLen; i += 1) {
    const x = a[i] || 0;
    const y = b[i] || 0;
    if (x > y) return 1;
    if (x < y) return -1;
  }
  return 0;
}

export class ProviderManager {
  constructor() {
    this.agua = new AguaDirectProvider();
    this.weather = new WeatherDirectClient();
    this.container = new ContainerApiClient();
    this.demo = new DemoProvider();
    this.prefs = {};
    this.mode = "standalone"; // "standalone" | "container" | "fallback" | "demo"
    this.servedByContainer = false;
    this.backendVersion = null;
    this.pollTimer = null;
    this.onStateCallback = null;
    this.lastPayload = null;
    this._lastDirectFetchAt = 0;
    this._lastContainerProbeAt = 0;
    this._containerProbeCooldownMs = 10000;
    this._lastAutoSyncKey = "";
    this._autoSyncPromise = null;
    this.listenersAttached = false;
  }

  _looksLikeContainerHttpOrigin() {
    if (typeof window === "undefined") return false;
    const isNative = typeof Capacitor !== "undefined" && typeof Capacitor.isNativePlatform === "function" && Capacitor.isNativePlatform();
    if (isNative) return false;
    const proto = window.location?.protocol || "";
    const port = window.location?.port || "";
    return (proto === "http:" || proto === "https:") && port !== "5173";
  }

  async init() {
    this.prefs = (await loadAllPrefs()) || {};
    this.servedByContainer = false;
    if (this._looksLikeContainerHttpOrigin()) {
      const sameOriginPing = await this.container.pingHealth("", this.prefs.container_api_token || "");
      this.servedByContainer = Boolean(sameOriginPing.ok);
      if (this.servedByContainer) {
        this._recordBackendVersion(sameOriginPing.data);
      }
    }
    if (this.servedByContainer) {
      this.prefs.app_mode = "container";
      this.prefs.container_url = "";
      await savePrefsPatch({ app_mode: "container", container_url: "" });
    }
    this.container.configure(this.prefs.container_url, this.prefs.container_api_token);
    this.demo.setProfile(this.prefs.demo_profile || "nobis_2ducts");
    await this.resolveActiveMode();
    this._attachPlatformListeners();
    return this.mode;
  }

  getMode() {
    return this.mode;
  }

  isContainerActive() {
    return this.mode === "container";
  }

  isServedByContainer() {
    return Boolean(this.servedByContainer);
  }

  getFrontendVersion() {
    return FRONTEND_VERSION_TAG;
  }

  getBackendVersion() {
    return this.isContainerActive() ? this.backendVersion : null;
  }

  getAppVersion() {
    return this.getBackendVersion() || this.getFrontendVersion();
  }

  getVersionInfo() {
    const frontend = this.getFrontendVersion();
    const backend = this.getBackendVersion();
    const differs = Boolean(backend && versionsDiffer(frontend, backend));
    const unified = backend || frontend;
    return {
      frontend,
      backend,
      differs,
      unified,
      display: differs ? `App ${frontend} · Serveur ${backend}` : unified,
    };
  }

  _recordBackendVersion(payload) {
    if (!payload || typeof payload !== "object") return;
    const raw = payload.backend_version || payload.docker_version || payload.version;
    if (raw) {
      this.backendVersion = formatVersionTag(raw);
    }
  }

  hasEverSyncedContainer() {
    if (this.servedByContainer || this.mode === "container" || this.mode === "fallback") {
      return true;
    }
    if (this.prefs?.container_ever_synced === "1") {
      return true;
    }
    const url = String(this.prefs?.container_url || "").trim();
    const tok = String(this.prefs?.container_api_token || "").trim();
    return Boolean(url && tok);
  }

  async _markContainerEverSynced() {
    if (this.servedByContainer) return;
    if (!this.prefs || typeof this.prefs !== "object") this.prefs = {};
    if (this.prefs.container_ever_synced === "1") return;
    this.prefs.container_ever_synced = "1";
    await savePrefsPatch({ container_ever_synced: "1" }).catch(() => { });
  }

  needsOnboarding() {
    if (this.servedByContainer || this.hasEverSyncedContainer()) return false;
    return !this.prefs.app_mode;
  }

  getBrands() {
    return getAllBrands();
  }

  getBrandPreset(brandId) {
    return getBrandPreset(brandId);
  }

  async resolveActiveMode() {
    const desired = this.prefs.app_mode || (this.servedByContainer ? "container" : "demo");
    if (desired === "demo") {
      this.mode = "demo";
      this.backendVersion = null;
      return this.mode;
    }
    if (desired === "container") {
      if (this.servedByContainer) {
        this.mode = "container";
        return this.mode;
      }
      const health = await this.container.pingHealth();
      if (health.ok) {
        this.mode = "container";
        this._recordBackendVersion(health.data);
        await this._markContainerEverSynced();
        this._triggerAutoBidirectionalSync();
        return this.mode;
      }
      const canFallback = this.prefs.fallback_to_cloud !== "0" && Boolean(this.prefs.agua_email && this.prefs.agua_password);
      this.mode = canFallback ? "fallback" : "container";
      if (this.mode !== "container") {
        this.backendVersion = null;
      }
      return this.mode;
    }
    this.mode = "standalone";
    this.backendVersion = null;
    return this.mode;
  }

  async _ensureContainerPreferredIfAvailable({ force = false } = {}) {
    if (this.servedByContainer || this.mode === "container") return true;
    if (this.prefs?.app_mode === "demo") return false;
    const hasContainerUrl = Boolean(String(this.prefs?.container_url || "").trim());
    if (!hasContainerUrl) return false;
    if (this.prefs?.app_mode !== "container" && this.mode !== "fallback") {
      return false;
    }
    const now = Date.now();
    if (!force && (now - this._lastContainerProbeAt) < this._containerProbeCooldownMs) {
      return false;
    }
    this._lastContainerProbeAt = now;
    try {
      const health = await this.container.pingHealth();
      if (health.ok) {
        this.mode = "container";
        this._recordBackendVersion(health.data);
        await this._markContainerEverSynced();
        this._triggerAutoBidirectionalSync();
        if (this.onStateCallback) {
          this.startLiveUpdates(this.onStateCallback);
        }
        if (typeof window !== "undefined" && typeof window.dispatchEvent === "function" && typeof CustomEvent === "function") {
          window.dispatchEvent(new CustomEvent("stove-mode-changed", { detail: { mode: "container" } }));
        }
        return true;
      }
    } catch {
      // Conteneur toujours injoignable
    }
    return false;
  }

  _triggerAutoBidirectionalSync() {
    if (this.servedByContainer || this.mode !== "container") return;
    const tok = String(this.prefs?.container_api_token || "").trim();
    if (!tok) return;
    const url = String(this.prefs?.container_url || "").trim().replace(/\/+$/, "");
    const syncKey = `${url}|${tok}|${this.hasLocalCloudCredentials() ? "1" : "0"}|${this.hasLocalWeatherConfig() ? "1" : "0"}`;
    if (this._lastAutoSyncKey === syncKey || this._autoSyncPromise) return;
    this._lastAutoSyncKey = syncKey;
    this._autoSyncPromise = this.syncCloudAndWeatherBidirectional({ url, token: tok })
      .then((res) => {
        if ((res?.pulledCloud || res?.pulledWeather) && typeof window !== "undefined" && typeof window.dispatchEvent === "function" && typeof CustomEvent === "function") {
          window.dispatchEvent(new CustomEvent("stove-prefs-synced", { detail: res }));
        }
        return res;
      })
      .catch(() => {
        this._lastAutoSyncKey = "";
      })
      .finally(() => {
        this._autoSyncPromise = null;
      });
  }

  _attachPlatformListeners() {
    if (this.listenersAttached) return;
    this.listenersAttached = true;
    try {
      App.addListener("appStateChange", async ({ isActive }) => {
        if (isActive && this.onStateCallback) {
          await this.resolveActiveMode();
          await this.pollNow().catch(() => { });
        }
      });
    } catch {
      // ignore outside native
    }
    try {
      Network.addListener("networkStatusChange", async (status) => {
        if (status.connected && this.prefs.app_mode === "container" && !this.servedByContainer) {
          const prevMode = this.mode;
          await this.resolveActiveMode();
          if (prevMode !== this.mode && this.onStateCallback) {
            await this.pollNow().catch(() => { });
          }
        }
      });
    } catch {
      // ignore outside native
    }
  }

  async _fetchDirectTelemetryPayload() {
    if (this.isContainerActive()) {
      return await this.getLatest();
    }
    const weatherData = await this.weather.fetchCurrent(this.prefs.weather_lat, this.prefs.weather_lon);
    const rawBuf = await this.agua.readBuffer(this.prefs);
    const decoded = decodeBufferToTelemetry(
      rawBuf,
      this.agua.rawRegistersMap,
      this.prefs,
      weatherData,
      this.agua.stoveName,
    );
    const payload = {
      frontend_version: FRONTEND_VERSION,
      active_mode: this.mode,
      stove_name: decoded.latest.stove_name,
      capabilities: decoded.capabilities,
      latest: decoded.latest,
      comm_status: {
        connected: true,
        comm_mode: "agua_cloud",
        last_sync_time: decoded.latest.timestamp,
        last_sync_epoch: decoded.latest.epoch,
      },
      settings: this.getPublicSettings(),
      registers: decoded.registers,
      silence_mode: { active: false, remaining_seconds: 0, end_epoch: 0 },
      weather_data: weatherData,
    };
    this.lastPayload = payload;
    this._lastDirectFetchAt = Date.now();
    return payload;
  }

  getPublicSettings() {
    return {
      ...this.prefs,
      agua_password: this.prefs.agua_password ? "********" : "",
      container_api_token: this.prefs.container_api_token ? "********" : "",
    };
  }

  _isDefaultWeather(src) {
    if (!src) return true;
    const lat = Number(src.weather_lat);
    const lon = Number(src.weather_lon);
    const isDefCoords = (!src.weather_lat || (Number.isFinite(lat) && lat.toFixed(4) === "48.8566"))
      && (!src.weather_lon || (Number.isFinite(lon) && lon.toFixed(4) === "2.3522"));
    const city = String(src.weather_city || "").trim();
    return isDefCoords && (!city || city.startsWith("Paris"));
  }

  hasLocalWeatherConfig() {
    return !this._isDefaultWeather(this.prefs)
      && Boolean(String(this.prefs?.weather_lat || "").trim() && String(this.prefs?.weather_lon || "").trim());
  }

  _remoteHasCloudCredentials(remoteSettings) {
    if (!remoteSettings || typeof remoteSettings !== "object") return false;
    return Boolean(String(remoteSettings.agua_email || "").trim() && String(remoteSettings.agua_password || "").trim());
  }

  _remoteHasWeatherConfig(remoteSettings) {
    if (!remoteSettings || typeof remoteSettings !== "object") return false;
    return !this._isDefaultWeather(remoteSettings)
      && Boolean(String(remoteSettings.weather_lat || "").trim() && String(remoteSettings.weather_lon || "").trim());
  }

  _isDefaultUiPref(key, val) {
    const s = String(val ?? "").trim();
    if (!s) return true;
    if (key === "duct_left_name") return s === "SX";
    if (key === "duct_right_name") return s === "DX";
    if (key === "cockpit_ui_mode") return s === "triarc";
    if (key === "pellet_bag_price_eur" || key === "pellet_bags_stock") {
      const n = Number(s);
      return !Number.isFinite(n) || n <= 0;
    }
    return false;
  }

  async _mirrorContainerSettingsToLocalPrefs(remoteSettings, { skipWeather = false, skipKeys = null } = {}) {
    if (!remoteSettings || typeof remoteSettings !== "object" || this.servedByContainer) return {};
    const sharedKeys = [
      "duct_left_name",
      "duct_right_name",
      "hopper_capacity_kg",
      "cockpit_ui_mode",
      "pellet_bag_price_eur",
      "pellet_bags_stock",
      "stove_name",
    ];
    if (!skipWeather && this._remoteHasWeatherConfig(remoteSettings)) {
      sharedKeys.push("weather_city", "weather_lat", "weather_lon");
    }
    const isFreshContainer = String(remoteSettings.setup_completed ?? "") === "0";
    const patch = {};
    for (const k of sharedKeys) {
      if (skipKeys && skipKeys.has(k)) continue;
      const val = remoteSettings[k];
      if (isFreshContainer && this._isDefaultUiPref(k, val)) continue;
      if (val !== undefined && val !== null && String(val) !== "" && String(val) !== String(this.prefs[k] ?? "")) {
        patch[k] = String(val);
      }
    }
    if (patch.weather_lat !== undefined || patch.weather_lon !== undefined) {
      this.weather.lastFetchTs = 0;
      this.weather.lastCoords = "";
    }
    if (Object.keys(patch).length > 0) {
      Object.assign(this.prefs, patch);
      await savePrefsPatch(patch);
    }
    return patch;
  }

  async loadDashboard(rangeKey = "24h") {
    if (this.mode !== "container" && this.mode !== "demo") {
      await this._ensureContainerPreferredIfAvailable({ force: true });
    }
    if (this.mode === "container") {
      const r = await this.container.request(`/api/dashboard?range_key=${encodeURIComponent(rangeKey)}`);
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const data = await r.json();
      this._recordBackendVersion(data);
      await this._markContainerEverSynced();
      await this._mirrorContainerSettingsToLocalPrefs(data?.settings);
      this.lastPayload = data;
      return data;
    }
    if (this.mode === "demo") {
      const w = await this.weather.fetchCurrent(this.prefs.weather_lat, this.prefs.weather_lon);
      const data = this.demo.buildPayload(this.getPublicSettings(), w);
      data.series = [];
      this.lastPayload = data;
      return data;
    }
    const data = await this._fetchDirectTelemetryPayload();
    data.series = [];
    return data;
  }

  async getLatest() {
    if (this.mode !== "container" && this.mode !== "demo") {
      await this._ensureContainerPreferredIfAvailable({ force: false });
    }
    if (this.mode === "container") {
      const r = await this.container.request("/api/latest");
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const data = await r.json();
      this._recordBackendVersion(data);
      await this._markContainerEverSynced();
      this.lastPayload = data;
      return data;
    }
    if (this.mode === "demo") {
      const w = await this.weather.fetchCurrent(this.prefs.weather_lat, this.prefs.weather_lon);
      const data = this.demo.buildPayload(this.getPublicSettings(), w);
      this.lastPayload = data;
      return data;
    }
    if (this.lastPayload && (Date.now() - this._lastDirectFetchAt) < 2500) {
      return this.lastPayload;
    }
    return this._fetchDirectTelemetryPayload();
  }

  async pollNow(force = false) {
    if (this.mode !== "container" && this.mode !== "demo") {
      await this._ensureContainerPreferredIfAvailable({ force: true });
    }
    if (this.mode === "container") {
      const r = await this.container.request("/api/poll-now", { method: "POST" });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      return await r.json();
    }
    if (force) this._lastDirectFetchAt = 0;
    const data = await this.getLatest();
    if (this.onStateCallback) this.onStateCallback(data);
    return { status: "ok", latest: data.latest, comm_status: data.comm_status };
  }

  async sendCommand(regKey, value, offset = null, extraHeaders = {}) {
    return this.sendCommandBatch([{ reg_key: regKey, value: Number(value), offset }], extraHeaders);
  }

  async sendCommandBatch(commands, extraHeaders = {}) {
    if (this.mode !== "container" && this.mode !== "demo") {
      await this._ensureContainerPreferredIfAvailable({ force: true });
    }
    if (this.mode === "container") {
      const ep = commands.length === 1 ? "/api/command" : "/api/command-batch";
      const body = commands.length === 1 ? commands[0] : { commands };
      const r = await this.container.request(ep, { method: "POST", headers: extraHeaders, body });
      if (!r.ok) {
        const err = await r.json().catch(() => ({}));
        throw new Error(_formatApiError(err, r.status));
      }
      return await r.json();
    }
    if (this.mode === "demo") {
      return this.demo.applyCommands(commands);
    }
    const res = await this.agua.writeRegistersBatch(this.prefs, commands);
    await this.pollNow(true).catch(() => { });
    return res;
  }

  async syncClock() {
    if (this.mode !== "container" && this.mode !== "demo") {
      await this._ensureContainerPreferredIfAvailable({ force: true });
    }
    if (this.mode === "container") {
      const r = await this.container.request("/api/sync-clock", { method: "POST" });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      return await r.json();
    }
    const now = new Date();
    const cmds = [
      { reg_key: "clock_hour_set", offset: 34048, value: now.getHours() },
      { reg_key: "clock_minute_set", offset: 34049, value: now.getMinutes() },
      { reg_key: "calendar_day_set", offset: 34050, value: now.getDate() },
      { reg_key: "calendar_month_set", offset: 34051, value: now.getMonth() + 1 },
      { reg_key: "calendar_year_set", offset: 34052, value: now.getFullYear() - 2000 },
      { reg_key: "calendar_day_week_set", offset: 34053, value: (now.getDay() + 6) % 7 + 1 },
    ];
    await this.sendCommandBatch(cmds);
    return { status: "ok", synced_to: now.toLocaleString("fr-FR") };
  }

  async activateSilence(durationHours = 2.0) {
    this._requireContainer("Le mode Silence");
    return this._containerJson("/api/silence/activate", {
      method: "POST",
      body: { duration_hours: durationHours },
    });
  }

  async deactivateSilence(overrideCommands = null) {
    this._requireContainer("Le mode Silence");
    return this._containerJson("/api/silence/deactivate", {
      method: "POST",
      body: overrideCommands ? { override_commands: overrideCommands } : {},
    });
  }

  async saveSettings(patch, extraHeaders = {}) {
    const cleanPatch = { ...patch };
    if (cleanPatch.agua_password === "********") delete cleanPatch.agua_password;
    if (cleanPatch.container_api_token === "********") delete cleanPatch.container_api_token;

    const cloudAuthKeys = [
      "agua_brand",
      "agua_api_url",
      "agua_customer_code",
      "agua_brand_id",
      "agua_brand_header",
      "agua_login_api_url",
      "agua_email",
      "agua_password",
    ];
    if (cloudAuthKeys.some((k) => k in cleanPatch)) {
      this.agua.tokenJwt = null;
      this.agua.refreshToken = null;
      this.agua.idDevice = "";
      this.agua.idProduct = "";
      this.agua.stoveName = "";
      this.agua.workingWriteEndpoint = null;
      this._lastDirectFetchAt = 0;
    }

    Object.assign(this.prefs, cleanPatch);
    await savePrefsPatch(cleanPatch);
    this.container.configure(this.prefs.container_url, this.prefs.container_api_token);
    if (cleanPatch.demo_profile) this.demo.setProfile(cleanPatch.demo_profile);

    if (this.mode !== "container" && !cleanPatch.app_mode && this.mode !== "demo") {
      await this._ensureContainerPreferredIfAvailable({ force: true });
    }

    if (this.mode === "container" && !cleanPatch.app_mode) {
      const r = await this.container.request("/api/settings", {
        method: "POST",
        headers: extraHeaders,
        body: cleanPatch,
      });
      if (!r.ok) {
        const err = await r.json().catch(() => ({}));
        throw new Error(_formatApiError(err, r.status));
      }
      return await r.json();
    }
    await this.resolveActiveMode();
    return { status: "ok", mode: this.mode, settings: this.getPublicSettings() };
  }

  async testCloudDirect(cfg) {
    if (this.mode !== "container" && this.mode !== "demo") {
      await this._ensureContainerPreferredIfAvailable({ force: true });
    }
    if (this.isContainerActive()) {
      return this._containerJson("/api/test-connection", {
        method: "POST",
        body: { comm_mode: "agua_cloud", ...cfg },
      });
    }
    const merged = { ...this.prefs, ...cfg };
    if (merged.agua_password === "********") merged.agua_password = this.prefs.agua_password;
    return await this.agua.loginAndDiscover(merged);
  }

  async testContainerConnection(url, token) {
    return await this.container.pingHealth(url, token);
  }

  async reverseGeocode(lat, lon) {
    if (this.mode !== "container" && this.mode !== "demo") {
      await this._ensureContainerPreferredIfAvailable({ force: true });
    }
    if (this.mode === "container") {
      return this._containerJson(`/api/reverse-geocode?lat=${encodeURIComponent(lat)}&lon=${encodeURIComponent(lon)}`);
    }
    const city = await this.weather.reverseGeocode(lat, lon);
    return { status: "ok", city, lat: String(lat), lon: String(lon) };
  }

  /**
   * Obtient la position GPS (Capacitor natif sur Android/iOS, navigator.geolocation sur Web sécurisé)
   * avec repli automatique par géolocalisation IP en contexte HTTP LAN ou si le GPS échoue.
   */
  async getCurrentPosition() {
    const isNative = typeof Capacitor !== "undefined"
      && typeof Capacitor.isNativePlatform === "function"
      && Capacitor.isNativePlatform();
    const opts = { enableHighAccuracy: false, timeout: 10000, maximumAge: 300000 };
    let lastError = null;

    if (isNative) {
      try {
        const perm = await Geolocation.checkPermissions();
        if (perm?.location !== "granted" && perm?.coarseLocation !== "granted") {
          const req = await Geolocation.requestPermissions();
          if (req?.location !== "granted" && req?.coarseLocation !== "granted") {
            const err = new Error("Permission de géolocalisation refusée sur l'appareil.");
            err.code = 1;
            throw err;
          }
        }
        const pos = await Geolocation.getCurrentPosition(opts);
        return { lat: pos.coords.latitude, lon: pos.coords.longitude, source: "gps" };
      } catch (err) {
        lastError = err;
      }
    } else if (typeof navigator !== "undefined" && navigator.geolocation && (typeof window === "undefined" || window.isSecureContext !== false)) {
      try {
        const pos = await new Promise((resolve, reject) => {
          navigator.geolocation.getCurrentPosition(resolve, reject, opts);
        });
        return { lat: pos.coords.latitude, lon: pos.coords.longitude, source: "gps" };
      } catch (err) {
        lastError = err;
      }
    }

    // Repli par IP publique (utile en HTTP LAN non sécurisé ou sans capteur GPS)
    if (this.mode !== "container" && this.mode !== "demo") {
      await this._ensureContainerPreferredIfAvailable({ force: true });
    }
    if (this.mode === "container") {
      const r = await this.container.request("/api/geolocate-ip");
      if (r.ok) {
        const data = await r.json();
        const lat = Number(data?.lat);
        const lon = Number(data?.lon);
        if (Number.isFinite(lat) && Number.isFinite(lon)) {
          return { lat, lon, city: String(data?.city || "").trim(), source: "ip" };
        }
      }
      if (lastError) throw lastError;
      const err = new Error("Géolocalisation via le conteneur indisponible.");
      err.code = 2;
      throw err;
    }

    const ipPos = await this.weather.geolocateByIp();
    if (ipPos) return ipPos;

    if (lastError) throw lastError;
    const err = new Error("Géolocalisation indisponible.");
    err.code = 2;
    throw err;
  }

  startLiveUpdates(onState) {
    if (this.pollTimer) {
      clearInterval(this.pollTimer);
      this.pollTimer = null;
    }
    this.onStateCallback = onState;
    if (this.mode === "container") {
      this.container.openSse(
        (evt) => {
          try {
            const msg = JSON.parse(evt.data);
            this._recordBackendVersion(msg);
            if (msg.latest) {
              this.lastPayload = msg;
              onState(msg);
            }
          } catch {
            // ignore
          }
        },
        () => {
          // fallback timer below covers temporary SSE loss
        },
      );
    } else {
      this.container.closeSse();
    }
    const intervalMs = Math.max(15000, Number(this.prefs.poll_interval_s || 60) * 1000);
    this.pollTimer = setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      this.getLatest().then((d) => onState(d)).catch(() => { });
    }, intervalMs);
  }

  stopLiveUpdates() {
    this.container.closeSse();
    if (this.pollTimer) {
      clearInterval(this.pollTimer);
      this.pollTimer = null;
    }
  }

  _requireContainer(feature = "Cette fonctionnalité") {
    if (this.mode !== "container") {
      throw new Error(`${feature} nécessite le Mode « + » (Conteneur Compagnon connecté).`);
    }
  }

  async _containerJson(path, opts = {}) {
    const r = await this.container.request(path, opts);
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      const e = new Error(_formatApiError(err, r.status));
      e.status = r.status;
      throw e;
    }
    return await r.json();
  }

  getContainerDownloadUrl(path) {
    return this.container.buildUrl(path, true);
  }

  async pingContainerHealth() {
    return await this.container.pingHealth();
  }

  // --- Actions Conteneur uniquement (Mode « + ») ---
  async refillHopper(payload, extraHeaders = {}) {
    this._requireContainer("La gestion trémie");
    return this._containerJson("/api/refill-hopper", { method: "POST", headers: extraHeaders, body: payload });
  }

  async pelletBatchRaz(pelletBrandOrPayload, extraHeaders = {}) {
    this._requireContainer("La réinitialisation de lot granulés");
    const body = typeof pelletBrandOrPayload === "string"
      ? { pellet_brand: pelletBrandOrPayload }
      : (pelletBrandOrPayload || {});
    return this._containerJson("/api/pellet-batch/raz", { method: "POST", headers: extraHeaders, body });
  }

  async getMatterStatus() {
    this._requireContainer("Le pont Matter");
    return this._containerJson("/api/matter/status");
  }

  async factoryResetMatter(extraHeaders = {}) {
    this._requireContainer("La réinitialisation Matter");
    return this._containerJson("/api/matter/factory-reset", { method: "POST", headers: extraHeaders });
  }

  async getSnapshots(extraHeaders = {}) {
    this._requireContainer("Les snapshots EEPROM");
    return this._containerJson("/api/snapshots", { headers: extraHeaders });
  }

  async getAguaRegistersMap(extraHeaders = {}) {
    this._requireContainer("La cartographie Cloud Agua");
    return this._containerJson("/api/agua-registers-map", { headers: extraHeaders });
  }

  async createSnapshot(name, refreshLive = false, extraHeaders = {}) {
    this._requireContainer("La création de snapshot");
    return this._containerJson("/api/snapshots", { method: "POST", headers: extraHeaders, body: { name, refresh_live: Boolean(refreshLive) } });
  }

  async restoreSnapshot(id, extraHeaders = {}) {
    this._requireContainer("La restauration de snapshot");
    return this._containerJson(`/api/snapshots/${encodeURIComponent(id)}/restore`, { method: "POST", headers: extraHeaders });
  }

  async deleteSnapshot(id, extraHeaders = {}) {
    this._requireContainer("La suppression de snapshot");
    return this._containerJson(`/api/snapshots/${encodeURIComponent(id)}`, { method: "DELETE", headers: extraHeaders });
  }

  async getLogs(severity = "ALL") {
    this._requireContainer("Les journaux serveur");
    return this._containerJson(`/api/logs?severity=${encodeURIComponent(severity)}`, { headers: { "Cache-Control": "no-store" } });
  }

  async reportClientError(severity, source, message, extraHeaders = {}) {
    if (this.mode !== "container") return { status: "ignored_standalone" };
    return this.container.request("/api/logs/client-error", {
      method: "POST",
      headers: extraHeaders,
      body: { severity, source, message },
    }).catch(() => null);
  }

  async getAudit() {
    this._requireContainer("L'historique d'audit");
    return this._containerJson("/api/audit");
  }

  async rollbackAudit(id, extraHeaders = {}) {
    this._requireContainer("Le rollback d'audit");
    return this._containerJson(`/api/rollback/${encodeURIComponent(id)}`, { method: "POST", headers: extraHeaders });
  }

  async getStorageStatus() {
    this._requireContainer("Le diagnostic stockage");
    return this._containerJson("/api/system/storage");
  }

  async getUpdateStatus() {
    this._requireContainer("Les mises à jour conteneur");
    return this._containerJson("/api/system/update/status");
  }

  async setUpdateConfig(cfg, extraHeaders = {}) {
    this._requireContainer("La configuration MAJ conteneur");
    return this._containerJson("/api/system/update/config", { method: "POST", headers: extraHeaders, body: cfg });
  }

  async checkUpdate(extraHeaders = {}) {
    this._requireContainer("La vérification MAJ conteneur");
    return this._containerJson("/api/system/update/check", { method: "POST", headers: extraHeaders });
  }

  async applyUpdate(extraHeaders = {}) {
    this._requireContainer("L'application MAJ conteneur");
    return this._containerJson("/api/system/update/apply", { method: "POST", headers: extraHeaders, timeoutMs: 60000 });
  }

  async rollbackUpdate(extraHeaders = {}) {
    this._requireContainer("Le rollback MAJ conteneur");
    return this._containerJson("/api/system/update/rollback", { method: "POST", headers: extraHeaders, timeoutMs: 30000 });
  }

  async restartBackend(extraHeaders = {}) {
    this._requireContainer("Le redémarrage serveur");
    return this._containerJson("/api/system/restart", { method: "POST", headers: extraHeaders });
  }

  async getPairingInfo() {
    this._requireContainer("L'appairage mobile");
    return this._containerJson("/api/system/pairing-info");
  }

  async rotatePairingToken(extraHeaders = {}) {
    this._requireContainer("La rotation du token d'appairage");
    return this._containerJson("/api/system/pairing-token/rotate", { method: "POST", headers: extraHeaders });
  }

  async createCloudSyncTicket(extraHeaders = {}) {
    this._requireContainer("La génération du QR Code de synchronisation");
    return this._containerJson("/api/system/cloud-credentials/ticket", { method: "POST", headers: extraHeaders });
  }

  async checkAndroidApk({ channel = "" } = {}) {
    const cleanChan = String(channel || "").trim().toLowerCase();
    if (this.isContainerActive()) {
      const qs = cleanChan ? `?channel=${encodeURIComponent(cleanChan)}` : "";
      const data = await this._containerJson(`/api/system/mobile-app/android${qs}`);
      const apkVer = String(data?.apk_version || "");
      return {
        ...data,
        installed_version: FRONTEND_VERSION,
        update_available: Boolean(apkVer && _compareSemver(apkVer, FRONTEND_VERSION) > 0),
      };
    }

    const reqChan = ["main", "next", "releases"].includes(cleanChan) ? cleanChan : "main";
    const urls = {
      next: `https://api.github.com/repos/${GITHUB_APK_REPO}/releases/tags/next-prerelease`,
      main: `https://api.github.com/repos/${GITHUB_APK_REPO}/releases/tags/main-prerelease`,
      releases: `https://api.github.com/repos/${GITHUB_APK_REPO}/releases/latest`,
    };
    const order = [reqChan, ...["releases", "main", "next"].filter((c) => c !== reqChan)];
    let lastNetworkErr = null;

    for (const matchedChan of order) {
      let resp;
      try {
        resp = await fetch(urls[matchedChan], { headers: { Accept: "application/vnd.github+json" } });
      } catch (err) {
        lastNetworkErr = err;
        continue;
      }
      if (!resp.ok) {
        if (resp.status !== 404) {
          lastNetworkErr = new Error(`GitHub a répondu HTTP ${resp.status}.`);
        }
        continue;
      }
      const data = await resp.json().catch(() => null);
      const assets = Array.isArray(data?.assets) ? data.assets : [];
      const apks = assets.filter((a) => {
        const name = String(a?.name || "").toLowerCase();
        const dl = String(a?.browser_download_url || "").trim();
        return name.endsWith(".apk") && dl.startsWith(`https://github.com/${GITHUB_APK_REPO}/releases/download/`);
      });
      if (apks.length === 0) continue;
      apks.sort((a, b) => Number(String(a.name).toLowerCase().endsWith("-debug.apk")) - Number(String(b.name).toLowerCase().endsWith("-debug.apk")));
      const asset = apks[0];

      const tagName = String(data?.tag_name || "").trim();
      let apkVer = "";
      if (/^v?\d+\.\d+/.test(tagName)) {
        apkVer = tagName.replace(/^v/i, "");
      } else {
        const m = String(data?.name || "").match(/\bv?(\d+\.\d+(?:\.\d+)*)\b/);
        if (m) apkVer = m[1];
      }
      if (!apkVer && (matchedChan === "main" || matchedChan === "next")) {
        try {
          const vr = await fetch(`https://raw.githubusercontent.com/${GITHUB_APK_REPO}/${matchedChan}/VERSION`);
          if (vr.ok) {
            const rawV = (await vr.text()).trim().replace(/^v/i, "");
            if (/^\d+\.\d+/.test(rawV)) apkVer = rawV;
          }
        } catch {
          // repli silencieux
        }
      }

      const assetName = String(asset.name || "StoveCockpit.apk");
      return {
        status: "ok",
        requested_channel: reqChan,
        resolved_channel: matchedChan,
        release_tag: tagName,
        release_name: String(data?.name || ""),
        apk_version: apkVer,
        server_version: "",
        installed_version: FRONTEND_VERSION,
        update_available: Boolean(apkVer && _compareSemver(apkVer, FRONTEND_VERSION) > 0),
        asset_name: assetName,
        size_bytes: Number(asset.size || 0),
        updated_at: String(asset.updated_at || data?.published_at || ""),
        download_url: String(asset.browser_download_url),
        html_url: String(data?.html_url || `https://github.com/${GITHUB_APK_REPO}/releases`),
        is_debug: assetName.toLowerCase().endsWith("-debug.apk"),
        fallback_used: matchedChan !== reqChan,
      };
    }

    if (lastNetworkErr) throw lastNetworkErr;
    return {
      status: "not_found",
      requested_channel: reqChan,
      resolved_channel: "",
      apk_version: "",
      installed_version: FRONTEND_VERSION,
      update_available: false,
      asset_name: "",
      size_bytes: 0,
      download_url: "",
      html_url: `https://github.com/${GITHUB_APK_REPO}/releases`,
      is_debug: false,
      fallback_used: false,
      message: "Aucun fichier .apk n'est encore disponible sur GitHub Releases.",
    };
  }

  hasLocalCloudCredentials() {
    const email = String(this.prefs?.agua_email || "").trim();
    const pass = String(this.prefs?.agua_password || "").trim();
    return Boolean(email && pass && pass !== "********");
  }

  _getContainerClient(targetUrl, targetTok) {
    const cleanUrl = String(targetUrl || "").trim().replace(/\/+$/, "");
    const cleanTok = String(targetTok || "").trim();
    const ownUrl = String(this.container?.baseUrl || "").trim().replace(/\/+$/, "");
    const ownTok = String(this.container?.apiToken || "").trim();
    if (cleanUrl === ownUrl && cleanTok === ownTok && this.container) {
      return this.container;
    }
    const client = new ContainerApiClient();
    client.configure(cleanUrl, cleanTok);
    return client;
  }

  async syncCloudAndWeatherBidirectional({ url, token, syncTicket = "" } = {}) {
    const result = { pushedCloud: false, pushedWeather: false, pulledCloud: false, pulledWeather: false };
    if (this.servedByContainer) return result;
    const targetUrl = String(url !== undefined ? url : (this.prefs.container_url || "")).trim().replace(/\/+$/, "");
    const targetTok = String(token !== undefined ? token : (this.prefs.container_api_token || "")).trim();
    if (!targetTok) return result;

    const client = this._getContainerClient(targetUrl, targetTok);
    let remoteSettings = null;
    try {
      let r = await client.request("/api/latest");
      if (!r || !r.ok) {
        r = await client.request("/api/dashboard?range_key=24h");
      }
      if (!r || !r.ok) return result;
      const data = await r.json();
      remoteSettings = data?.settings || null;
    } catch {
      return result;
    }
    if (!remoteSettings || typeof remoteSettings !== "object") return result;

    const phoneHasCloud = this.hasLocalCloudCredentials();
    const phoneHasWeather = this.hasLocalWeatherConfig();
    const containerHasCloud = this._remoteHasCloudCredentials(remoteSettings);
    const containerHasWeather = this._remoteHasWeatherConfig(remoteSettings);

    let remainingTicket = String(syncTicket || "").trim();

    // 1. Téléphone -> Conteneur uniquement pour les blocs non configurés côté conteneur
    const cloudKeys = [
      "agua_brand",
      "agua_api_url",
      "agua_customer_code",
      "agua_brand_id",
      "agua_brand_header",
      "agua_login_api_url",
      "agua_email",
      "agua_password",
      "agua_uuid",
      "agua_id_device",
      "agua_id_product",
      "stove_name",
      "hopper_capacity_kg",
    ];
    const weatherKeys = ["weather_city", "weather_lat", "weather_lon"];
    const uiPrefKeys = [
      "duct_left_name",
      "duct_right_name",
      "cockpit_ui_mode",
      "pellet_bag_price_eur",
      "pellet_bags_stock",
    ];
    const toPush = {};
    const pushedUiKeys = new Set();
    if (!containerHasCloud && phoneHasCloud) {
      for (const k of cloudKeys) {
        const v = this.prefs?.[k];
        if (v !== undefined && v !== null && String(v) !== "" && String(v) !== "********") {
          toPush[k] = String(v);
        }
      }
    }
    if (!containerHasWeather && phoneHasWeather) {
      for (const k of weatherKeys) {
        const v = this.prefs?.[k];
        if (v !== undefined && v !== null && String(v) !== "") {
          toPush[k] = String(v);
        }
      }
    }
    const containerUninitialized = String(remoteSettings.setup_completed ?? "") === "0"
      || (!containerHasCloud && !containerHasWeather);
    if (containerUninitialized) {
      for (const k of uiPrefKeys) {
        const remoteVal = remoteSettings[k];
        const phoneVal = this.prefs?.[k];
        if (this._isDefaultUiPref(k, remoteVal) && !this._isDefaultUiPref(k, phoneVal)) {
          toPush[k] = String(phoneVal);
          pushedUiKeys.add(k);
        }
      }
    }

    if (Object.keys(toPush).length > 0) {
      try {
        await this.pushCloudCredentialsToContainer({
          url: targetUrl,
          token: targetTok,
          syncTicket: remainingTicket,
          activateCloudMode: Boolean(!containerHasCloud && phoneHasCloud),
          credentials: toPush,
        });
        remainingTicket = "";
        result.pushedCloud = Boolean(!containerHasCloud && phoneHasCloud);
        result.pushedWeather = Boolean(!containerHasWeather && phoneHasWeather);
      } catch (err) {
        if (!toPush.agua_email && !toPush.agua_password && toPush.weather_lat && err?.status === 404) {
          const wr = await client.request("/api/settings", {
            method: "POST",
            body: {
              weather_city: String(this.prefs.weather_city || ""),
              weather_lat: String(this.prefs.weather_lat || ""),
              weather_lon: String(this.prefs.weather_lon || ""),
            },
          });
          if (!wr || !wr.ok) throw err;
          result.pushedWeather = true;
        } else {
          throw err;
        }
      }
    }

    // 2. Conteneur -> Téléphone : initialise le téléphone OU gagne en cas de conflit
    const hadPhoneCloud = phoneHasCloud;
    const prevEmail = String(this.prefs?.agua_email || "").trim();
    const prevPass = String(this.prefs?.agua_password || "").trim();
    const prevBrand = String(this.prefs?.agua_brand || "").trim();
    const prevWeatherCity = String(this.prefs?.weather_city || "").trim();
    const prevWeatherLat = String(this.prefs?.weather_lat || "").trim();
    const prevWeatherLon = String(this.prefs?.weather_lon || "").trim();

    if (containerHasCloud) {
      const pulled = await this.pullCloudCredentialsFromContainer({
        url: targetUrl,
        token: targetTok,
        syncTicket: remainingTicket,
        allowCloud: true,
        allowWeather: containerHasWeather && !result.pushedWeather,
      });
      remainingTicket = "";
      result.pulledCloud = Boolean(
        pulled
        && pulled.agua_email
        && (
          !hadPhoneCloud
          || pulled.agua_email !== prevEmail
          || pulled.agua_password !== prevPass
          || (pulled.agua_brand && pulled.agua_brand !== prevBrand)
        )
      );
      if (
        containerHasWeather
        && !result.pushedWeather
        && pulled
        && (pulled.weather_lat || pulled.weather_lon)
        && (
          !phoneHasWeather
          || String(pulled.weather_lat || "") !== prevWeatherLat
          || String(pulled.weather_lon || "") !== prevWeatherLon
          || String(pulled.weather_city || "") !== prevWeatherCity
        )
      ) {
        result.pulledWeather = true;
      }
    }

    await this._markContainerEverSynced();
    const mirrored = await this._mirrorContainerSettingsToLocalPrefs(remoteSettings, {
      skipWeather: result.pushedWeather,
      skipKeys: pushedUiKeys,
    });
    if (
      containerHasWeather
      && !result.pushedWeather
      && (
        !phoneHasWeather
        || mirrored.weather_city !== undefined
        || mirrored.weather_lat !== undefined
        || mirrored.weather_lon !== undefined
      )
    ) {
      result.pulledWeather = true;
    }
    return result;
  }

  async syncWeatherOnContainerConnect({ url, token, syncTicket = "" } = {}) {
    return await this.syncCloudAndWeatherBidirectional({ url, token, syncTicket });
  }

  async pushCloudCredentialsToContainer({ url, token, syncTicket = "", activateCloudMode = true, credentials = null } = {}) {
    const targetUrl = String(url !== undefined ? url : (this.prefs.container_url || "")).trim().replace(/\/+$/, "");
    const targetTok = String(token || this.prefs.container_api_token || "").trim();
    if (!targetTok) {
      throw new Error("Token API du conteneur requis pour chiffrer l'envoi des identifiants.");
    }
    const src = credentials || this.prefs || {};
    const creds = {};
    for (const key of SYNCABLE_CLOUD_KEYS) {
      const val = src[key];
      if (val !== undefined && val !== null && String(val) !== "" && String(val) !== "********") {
        creds[key] = String(val);
      }
    }
    const hasCloud = Boolean(creds.agua_email && creds.agua_password);
    const hasWeather = Boolean(creds.weather_lat && creds.weather_lon);
    const hasUiPrefs = [
      "duct_left_name",
      "duct_right_name",
      "cockpit_ui_mode",
      "pellet_bag_price_eur",
      "pellet_bags_stock",
      "stove_name",
      "hopper_capacity_kg",
    ].some((k) => Boolean(creds[k]));
    if (!hasCloud && !hasWeather && !hasUiPrefs) {
      throw new Error("Aucun identifiant Cloud ni coordonnée météo renseigné dans l'application.");
    }

    const cleanTicket = String(syncTicket || "").trim();
    const authProof = cleanTicket;
    const envelope = await encryptCredEnvelope(creds, targetTok, authProof);

    const client = this._getContainerClient(targetUrl, targetTok);
    const r = await client.request("/api/system/cloud-credentials/import", {
      method: "POST",
      body: {
        envelope,
        ...(cleanTicket ? { sync_ticket: cleanTicket } : {}),
        activate_cloud_mode: Boolean(activateCloudMode && hasCloud),
      },
    });
    if (!r.ok) {
      const errBody = await r.json().catch(() => ({}));
      const err = new Error(_formatApiError(errBody, r.status));
      err.status = r.status;
      throw err;
    }
    return await r.json();
  }

  async pullCloudCredentialsFromContainer({ url, token, syncTicket = "", onlyMissing = false, allowCloud = null, allowWeather = null } = {}) {
    const targetUrl = String(url !== undefined ? url : (this.prefs.container_url || "")).trim().replace(/\/+$/, "");
    const targetTok = String(token || this.prefs.container_api_token || "").trim();
    if (!targetTok) {
      throw new Error("Token API du conteneur requis pour déchiffrer les identifiants.");
    }
    const cleanTicket = String(syncTicket || "").trim();
    const authProof = cleanTicket;

    const client = this._getContainerClient(targetUrl, targetTok);
    const r = await client.request("/api/system/cloud-credentials/export", {
      method: "POST",
      body: cleanTicket ? { sync_ticket: cleanTicket } : {},
    });
    if (!r.ok) {
      const errBody = await r.json().catch(() => ({}));
      const err = new Error(_formatApiError(errBody, r.status));
      err.status = r.status;
      throw err;
    }
    const data = await r.json();
    const decrypted = await decryptCredEnvelope(data.envelope, targetTok, authProof);
    let patchToApply = decrypted;
    if (onlyMissing || allowCloud !== null || allowWeather !== null) {
      const weatherKeys = new Set(["weather_city", "weather_lat", "weather_lon"]);
      const effAllowCloud = allowCloud !== null ? Boolean(allowCloud) : !this.hasLocalCloudCredentials();
      const effAllowWeather = allowWeather !== null ? Boolean(allowWeather) : !this.hasLocalWeatherConfig();
      patchToApply = {};
      for (const [k, v] of Object.entries(decrypted || {})) {
        if (weatherKeys.has(k)) {
          if (effAllowWeather) patchToApply[k] = v;
        } else if (effAllowCloud) {
          patchToApply[k] = v;
        }
      }
    }
    const changed = {};
    for (const [k, v] of Object.entries(patchToApply)) {
      if (String(this.prefs?.[k] ?? "") !== String(v ?? "")) {
        changed[k] = v;
      }
    }
    if (Object.keys(changed).length > 0) {
      Object.assign(this.prefs, changed);
      await savePrefsPatch(changed);
    }
    if (changed.weather_lat || changed.weather_lon) {
      this.weather.lastFetchTs = 0;
      this.weather.lastCoords = "";
    }
    if (changed.agua_email || changed.agua_password) {
      this.agua.tokenJwt = null;
      this.agua.refreshToken = null;
      this.agua.idDevice = "";
      this.agua.idProduct = "";
      this.agua.stoveName = "";
      this.agua.workingWriteEndpoint = null;
      this._lastDirectFetchAt = 0;
    }
    return patchToApply;
  }

  async testConnection(payloadOrHeaders = null, extraHeaders = {}) {
    if (this.mode !== "container" && this.mode !== "demo") {
      await this._ensureContainerPreferredIfAvailable({ force: true });
    }
    const isPayload = Boolean(
      payloadOrHeaders
      && typeof payloadOrHeaders === "object"
      && (
        "comm_mode" in payloadOrHeaders
        || "agua_email" in payloadOrHeaders
        || "local_gateway_url" in payloadOrHeaders
        || "agua_brand" in payloadOrHeaders
      )
    );
    const body = isPayload ? payloadOrHeaders : {};
    const headers = isPayload ? (extraHeaders || {}) : (payloadOrHeaders || {});
    if (this.mode === "container") {
      return this._containerJson("/api/test-connection", { method: "POST", headers, body });
    }
    if (this.mode === "demo") {
      return { status: "ok", mode: "demo", message: "Mode Démo actif" };
    }
    return await this.testCloudDirect(isPayload ? payloadOrHeaders : this.prefs);
  }

  async testWebhook(extraHeaders = {}) {
    this._requireContainer("Le test Webhook");
    return this._containerJson("/api/test-webhook", { method: "POST", headers: extraHeaders });
  }

  async downloadBackupBlob(extraHeaders = {}) {
    this._requireContainer("La sauvegarde ZIP");
    const r = await this.container.request("/api/system/backup", { method: "GET", headers: extraHeaders, timeoutMs: 60000 });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(_formatApiError(err, r.status));
    }
    return r;
  }

  async restoreBackupFile(file, extraHeaders = {}) {
    this._requireContainer("La restauration ZIP");
    return this._containerJson("/api/system/backup/restore", {
      method: "POST",
      headers: { ...extraHeaders, "Content-Type": "application/zip" },
      body: file,
      timeoutMs: 60000,
    });
  }

  // --- Copilote / Conseils & Profils Conteneur (100 % lecture seule) ---
  async getHouseProfile() {
    this._requireContainer("Le profil logement");
    return this._containerJson("/api/settings/house-profile");
  }

  async saveHouseProfile(payload, extraHeaders = {}) {
    this._requireContainer("Le profil logement");
    return this._containerJson("/api/settings/house-profile", { method: "PUT", headers: extraHeaders, body: payload });
  }

  async getSecondaryHeatingProfile() {
    this._requireContainer("Le profil chauffage secondaire");
    return this._containerJson("/api/settings/secondary-heating");
  }

  async saveSecondaryHeatingProfile(payload, extraHeaders = {}) {
    this._requireContainer("Le profil chauffage secondaire");
    return this._containerJson("/api/settings/secondary-heating", { method: "PUT", headers: extraHeaders, body: payload });
  }

  async getNotificationPreferences() {
    this._requireContainer("Les préférences de notifications");
    return this._containerJson("/api/settings/notifications");
  }

  async saveNotificationPreferences(payload, extraHeaders = {}) {
    this._requireContainer("Les préférences de notifications");
    return this._containerJson("/api/settings/notifications", { method: "PUT", headers: extraHeaders, body: payload });
  }

  async getAdvisorCards() {
    this._requireContainer("Le Copilote / Conseils");
    return this._containerJson("/api/advisor/cards");
  }

  async postAdvisorCardAction(cardId, status, notes = null, extraHeaders = {}) {
    this._requireContainer("Le Copilote / Conseils");
    return this._containerJson(`/api/advisor/cards/${encodeURIComponent(cardId)}/action`, {
      method: "POST",
      headers: extraHeaders,
      body: { status, ...(notes ? { notes } : {}) },
    });
  }

  async getAdvisorChronoAudit() {
    this._requireContainer("L'audit Chrono");
    return this._containerJson("/api/advisor/chrono-audit");
  }

  async postAdvisorWhatIf(payload, extraHeaders = {}) {
    this._requireContainer("Le simulateur What-If");
    return this._containerJson("/api/advisor/what-if", { method: "POST", headers: extraHeaders, body: payload });
  }

  async getAdvisorZones() {
    this._requireContainer("L'équilibrage 3 zones");
    return this._containerJson("/api/advisor/zones");
  }

  async getAdvisorEnergyLegal() {
    this._requireContainer("L'arbitrage énergétique et le carnet légal");
    return this._containerJson("/api/advisor/energy-legal");
  }

  async getAdvisorHealth() {
    this._requireContainer("La supervision prédictive Nobis A10");
    return this._containerJson("/api/advisor/health");
  }

  async getPelletForecast() {
    this._requireContainer("Les prévisions granulés 7 jours");
    return this._containerJson("/api/pellets/forecast");
  }

  async setSecondaryOverride(dateIso, secondaryOverride = true, extraHeaders = {}) {
    this._requireContainer("Le marquage chauffage secondaire");
    return this._containerJson("/api/pellets/secondary-override", {
      method: "POST",
      headers: extraHeaders,
      body: { date_iso: dateIso, secondary_override: Boolean(secondaryOverride) },
    });
  }

  async getMaintenanceEvents() {
    this._requireContainer("Le carnet d'entretien légal");
    return this._containerJson("/api/maintenance/events");
  }

  async addMaintenanceEvent(payload, extraHeaders = {}) {
    this._requireContainer("L'ajout d'un entretien légal");
    return this._containerJson("/api/maintenance/events", { method: "POST", headers: extraHeaders, body: payload });
  }

  async deleteMaintenanceEvent(eventId, extraHeaders = {}) {
    this._requireContainer("La suppression d'un entretien légal");
    return this._containerJson(`/api/maintenance/events/${encodeURIComponent(eventId)}`, {
      method: "DELETE",
      headers: extraHeaders,
    });
  }

  async recalibrateThermalModel(extraHeaders = {}) {
    this._requireContainer("La calibration thermique 2R2C");
    return this._containerJson("/api/advisor/recalibrate-thermal", { method: "POST", headers: extraHeaders });
  }
}
