import { describe, expect, it, vi } from "vitest";
import { ProviderManager } from "../src/providers/manager.js";
import { FRONTEND_VERSION, FRONTEND_VERSION_TAG } from "../src/version.js";
import { decryptCredEnvelope, encryptCredEnvelope } from "../src/security/cred_envelope.js";

describe("ProviderManager", () => {
  it("passe en mode demo et pilote le poêle virtuel sans réseau", async () => {
    const pm = new ProviderManager();
    pm.prefs = { app_mode: "demo", demo_profile: "hydro", agua_uuid: "u-demo" };
    pm.demo.setProfile("hydro");
    await pm.resolveActiveMode();

    expect(pm.getMode()).toBe("demo");
    expect(pm.isContainerActive()).toBe(false);

    const dash = await pm.loadDashboard("24h");
    expect(dash.capabilities.stove_type).toBe("hydro");
    expect(dash.capabilities.ducts).toEqual([]);

    await pm.sendCommand("temp_amb_setpoint", 62);
    const latest = await pm.getLatest();
    expect(latest.latest.temp_amb_setpoint).toBe(62);
  });

  it("bascule automatiquement en mode fallback quand le conteneur est injoignable hors LAN", async () => {
    const pm = new ProviderManager();
    pm.prefs = {
      app_mode: "container",
      container_url: "http://192.168.1.99:8080",
      fallback_to_cloud: "1",
      agua_email: "user@example.com",
      agua_password: "secret",
    };
    vi.spyOn(pm.container, "pingHealth").mockResolvedValue({ ok: false, error: "timeout" });

    const mode = await pm.resolveActiveMode();
    expect(mode).toBe("fallback");
    expect(pm.isContainerActive()).toBe(false);
  });

  it("active le mode container lorsque /health répond healthy", async () => {
    const pm = new ProviderManager();
    pm.prefs = {
      app_mode: "container",
      container_url: "http://192.168.1.50:8080",
      container_api_token: "tok-123",
    };
    vi.spyOn(pm.container, "pingHealth").mockResolvedValue({ ok: true, data: { status: "healthy" } });

    const mode = await pm.resolveActiveMode();
    expect(mode).toBe("container");
    expect(pm.isContainerActive()).toBe(true);
  });

  it("bloque les actions exclusives conteneur lorsque Mode + est inactif", async () => {
    const pm = new ProviderManager();
    pm.prefs = { app_mode: "standalone" };
    await pm.resolveActiveMode();
    await expect(pm.refillHopper({ target_pct: 100 })).rejects.toThrow(/Mode « \+ »/);
    await expect(pm.activateSilence(2)).rejects.toThrow(/Mode « \+ »/);
    await expect(pm.deactivateSilence()).rejects.toThrow(/Mode « \+ »/);
  });

  it("gère le mode Silence uniquement côté conteneur et dissocie versions Frontend / Backend", async () => {
    const pm = new ProviderManager();
    pm.prefs = { app_mode: "container", container_url: "http://192.168.1.50:8080" };
    vi.spyOn(pm.container, "pingHealth").mockResolvedValue({
      ok: true,
      data: { status: "healthy", version: "2.9.0", backend_version: "2.9.0", docker_version: "v2.9.0" },
    });
    const reqSpy = vi.spyOn(pm.container, "request").mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ status: "ok", silence_mode: { active: true, duration_hours: 2 } }),
    });

    await pm.resolveActiveMode();
    expect(pm.getFrontendVersion()).toBe(FRONTEND_VERSION_TAG);
    expect(pm.getBackendVersion()).toBe("v2.9.0");
    expect(pm.getAppVersion()).toBe("v2.9.0");
    expect(pm.getVersionInfo()).toEqual({
      frontend: FRONTEND_VERSION_TAG,
      backend: "v2.9.0",
      differs: true,
      unified: "v2.9.0",
      display: `App ${FRONTEND_VERSION_TAG} · Serveur v2.9.0`,
    });

    const res = await pm.activateSilence(2);
    expect(res.silence_mode.active).toBe(true);
    expect(reqSpy).toHaveBeenCalledWith("/api/silence/activate", expect.objectContaining({ method: "POST" }));

    pm.container.pingHealth.mockResolvedValueOnce({
      ok: true,
      data: { status: "healthy", version: FRONTEND_VERSION, backend_version: FRONTEND_VERSION, docker_version: FRONTEND_VERSION_TAG },
    });
    await pm.resolveActiveMode();
    expect(pm.getVersionInfo()).toEqual({
      frontend: FRONTEND_VERSION_TAG,
      backend: FRONTEND_VERSION_TAG,
      differs: false,
      unified: FRONTEND_VERSION_TAG,
      display: FRONTEND_VERSION_TAG,
    });

    pm.prefs.app_mode = "demo";
    await pm.resolveActiveMode();
    expect(pm.getBackendVersion()).toBeNull();
    expect(pm.getAppVersion()).toBe(FRONTEND_VERSION_TAG);
    expect(pm.getVersionInfo()).toEqual({
      frontend: FRONTEND_VERSION_TAG,
      backend: null,
      differs: false,
      unified: FRONTEND_VERSION_TAG,
      display: FRONTEND_VERSION_TAG,
    });
  });

  it("synchronise automatiquement Cloud & Météo de manière bidirectionnelle (téléphone <-> conteneur)", async () => {
    const tok = "tok-bidir-secret";
    // 1. Téléphone configuré, conteneur vierge -> pousse Cloud + Météo vers conteneur
    const pmPush = new ProviderManager();
    pmPush.prefs = {
      app_mode: "container",
      container_url: "http://192.168.1.50:8080",
      container_api_token: tok,
      agua_brand: "nobis",
      agua_email: "phone@example.com",
      agua_password: "phone-password",
      weather_city: "Lyon",
      weather_lat: "45.7640",
      weather_lon: "4.8357",
    };
    pmPush.container.configure(pmPush.prefs.container_url, tok);
    let pushedBody = null;
    const reqPush = vi.spyOn(pmPush.container, "request").mockImplementation(async (path, opts) => {
      if (path === "/api/latest") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            settings: { agua_email: "", agua_password: "", weather_city: "Paris (75000)", weather_lat: "48.8566", weather_lon: "2.3522" },
          }),
        };
      }
      if (path === "/api/system/cloud-credentials/import") {
        pushedBody = opts.body;
        return { ok: true, status: 200, json: async () => ({ status: "ok", comm_mode: "agua_cloud" }) };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    });
    const res1 = await pmPush.syncCloudAndWeatherBidirectional();
    expect(res1).toEqual({ pushedCloud: true, pushedWeather: true, pulledCloud: false, pulledWeather: false });
    const imported = await decryptCredEnvelope(pushedBody.envelope, tok, "");
    expect(imported.agua_email).toBe("phone@example.com");
    expect(imported.agua_password).toBe("phone-password");
    expect(imported.weather_city).toBe("Lyon");
    reqPush.mockRestore();

    // 2. Conteneur configuré, téléphone vierge -> récupère Cloud + Météo vers téléphone
    const pmPull = new ProviderManager();
    pmPull.prefs = {
      app_mode: "container",
      container_url: "http://192.168.1.50:8080",
      container_api_token: tok,
      weather_city: "Paris (75000)",
      weather_lat: "48.8566",
      weather_lon: "2.3522",
    };
    pmPull.container.configure(pmPull.prefs.container_url, tok);
    const exportEnvelope = await encryptCredEnvelope({
      agua_brand: "piazzetta",
      agua_email: "docker@example.com",
      agua_password: "docker-password",
      weather_city: "Annecy",
      weather_lat: "45.8992",
      weather_lon: "6.1294",
    }, tok, "");
    const reqPull = vi.spyOn(pmPull.container, "request").mockImplementation(async (path) => {
      if (path === "/api/latest") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            settings: {
              agua_email: "docker@example.com",
              agua_password: "********",
              weather_city: "Annecy",
              weather_lat: "45.8992",
              weather_lon: "6.1294",
            },
          }),
        };
      }
      if (path === "/api/system/cloud-credentials/export") {
        return { ok: true, status: 200, json: async () => ({ status: "ok", envelope: exportEnvelope }) };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    });
    const res2 = await pmPull.syncCloudAndWeatherBidirectional();
    expect(res2).toEqual({ pushedCloud: false, pushedWeather: false, pulledCloud: true, pulledWeather: true });
    expect(pmPull.prefs.agua_email).toBe("docker@example.com");
    expect(pmPull.prefs.agua_password).toBe("docker-password");
    expect(pmPull.prefs.weather_city).toBe("Annecy");
    reqPull.mockRestore();

    // 3. Cas mixte : Téléphone a la météo (Grenoble), Conteneur a le Cloud -> transfert croisé sans écraser
    const pmMixed = new ProviderManager();
    pmMixed.prefs = {
      app_mode: "container",
      container_url: "http://192.168.1.50:8080",
      container_api_token: tok,
      weather_city: "Grenoble",
      weather_lat: "45.1885",
      weather_lon: "5.7245",
    };
    pmMixed.container.configure(pmMixed.prefs.container_url, tok);
    let mixedPush = null;
    const reqMixed = vi.spyOn(pmMixed.container, "request").mockImplementation(async (path, opts) => {
      if (path === "/api/latest") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            settings: {
              agua_email: "docker@example.com",
              agua_password: "********",
              weather_city: "Paris (75000)",
              weather_lat: "48.8566",
              weather_lon: "2.3522",
            },
          }),
        };
      }
      if (path === "/api/system/cloud-credentials/import") {
        mixedPush = opts.body;
        return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
      }
      if (path === "/api/system/cloud-credentials/export") {
        return { ok: true, status: 200, json: async () => ({ status: "ok", envelope: exportEnvelope }) };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    });
    const res3 = await pmMixed.syncCloudAndWeatherBidirectional();
    expect(res3).toEqual({ pushedCloud: false, pushedWeather: true, pulledCloud: true, pulledWeather: false });
    const mixedImported = await decryptCredEnvelope(mixedPush.envelope, tok, "");
    expect(mixedImported.weather_city).toBe("Grenoble");
    expect(pmMixed.prefs.agua_email).toBe("docker@example.com");
    expect(pmMixed.prefs.weather_city).toBe("Grenoble"); // Préservée
    reqMixed.mockRestore();

    // 4. Conflit : téléphone ET conteneur configurés différemment -> le conteneur gagne sur Cloud, Météo et préférences UI
    const pmConflict = new ProviderManager();
    pmConflict.prefs = {
      app_mode: "container",
      container_url: "http://192.168.1.50:8080",
      container_api_token: tok,
      agua_brand: "nobis",
      agua_email: "alice-phone@example.com",
      agua_password: "alice-password",
      weather_city: "Bordeaux (33000)",
      weather_lat: "44.8378",
      weather_lon: "-0.5792",
      duct_left_name: "Salon",
      cockpit_ui_mode: "bento",
      pellet_bag_price_eur: "5.2",
    };
    pmConflict.container.configure(pmConflict.prefs.container_url, tok);
    let conflictImportCalled = false;
    const conflictExportEnv = await encryptCredEnvelope({
      agua_brand: "piazzetta",
      agua_email: "docker-master@example.com",
      agua_password: "docker-master-password",
      weather_city: "Annecy",
      weather_lat: "45.8992",
      weather_lon: "6.1294",
    }, tok, "");
    const reqConflict = vi.spyOn(pmConflict.container, "request").mockImplementation(async (path) => {
      if (path === "/api/latest") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            settings: {
              setup_completed: "1",
              agua_brand: "piazzetta",
              agua_email: "docker-master@example.com",
              agua_password: "********",
              weather_city: "Annecy",
              weather_lat: "45.8992",
              weather_lon: "6.1294",
              duct_left_name: "Couloir",
              cockpit_ui_mode: "thermostat",
              pellet_bag_price_eur: "6.4",
            },
          }),
        };
      }
      if (path === "/api/system/cloud-credentials/import") {
        conflictImportCalled = true;
        return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
      }
      if (path === "/api/system/cloud-credentials/export") {
        return { ok: true, status: 200, json: async () => ({ status: "ok", envelope: conflictExportEnv }) };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    });
    const res4 = await pmConflict.syncCloudAndWeatherBidirectional();
    expect(conflictImportCalled).toBe(false);
    expect(res4).toEqual({ pushedCloud: false, pushedWeather: false, pulledCloud: true, pulledWeather: true });
    expect(pmConflict.prefs.agua_brand).toBe("piazzetta");
    expect(pmConflict.prefs.agua_email).toBe("docker-master@example.com");
    expect(pmConflict.prefs.agua_password).toBe("docker-master-password");
    expect(pmConflict.prefs.weather_city).toBe("Annecy");
    expect(pmConflict.prefs.duct_left_name).toBe("Couloir");
    expect(pmConflict.prefs.cockpit_ui_mode).toBe("thermostat");
    expect(pmConflict.prefs.pellet_bag_price_eur).toBe("6.4");
    reqConflict.mockRestore();

    // 5. Conteneur neuf (setup_completed: "0") -> téléphone pousse aussi ses préférences UI & pellets
    const pmFresh = new ProviderManager();
    pmFresh.prefs = {
      app_mode: "container",
      container_url: "http://192.168.1.50:8080",
      container_api_token: tok,
      agua_brand: "nobis",
      agua_email: "phone@example.com",
      agua_password: "phone-password",
      weather_city: "Lyon",
      weather_lat: "45.7640",
      weather_lon: "4.8357",
      duct_left_name: "Salle",
      cockpit_ui_mode: "bento",
      pellet_bag_price_eur: "5.90",
    };
    pmFresh.container.configure(pmFresh.prefs.container_url, tok);
    let freshPushBody = null;
    const reqFresh = vi.spyOn(pmFresh.container, "request").mockImplementation(async (path, opts) => {
      if (path === "/api/latest") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            settings: {
              setup_completed: "0",
              agua_email: "",
              agua_password: "",
              weather_city: "",
              weather_lat: "",
              weather_lon: "",
              duct_left_name: "SX",
              cockpit_ui_mode: "triarc",
              pellet_bag_price_eur: "",
            },
          }),
        };
      }
      if (path === "/api/system/cloud-credentials/import") {
        freshPushBody = opts.body;
        return { ok: true, status: 200, json: async () => ({ status: "ok", comm_mode: "agua_cloud" }) };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    });
    const res5 = await pmFresh.syncCloudAndWeatherBidirectional();
    expect(res5).toEqual({ pushedCloud: true, pushedWeather: true, pulledCloud: false, pulledWeather: false });
    const freshImported = await decryptCredEnvelope(freshPushBody.envelope, tok, "");
    expect(freshImported.duct_left_name).toBe("Salle");
    expect(freshImported.cockpit_ui_mode).toBe("bento");
    expect(freshImported.pellet_bag_price_eur).toBe("5.90");
    expect(pmFresh.prefs.duct_left_name).toBe("Salle");
    reqFresh.mockRestore();
  });

  it("ne contacte jamais le Cloud directement depuis le smartphone lorsque le conteneur est disponible", async () => {
    const pm = new ProviderManager();
    pm.prefs = {
      app_mode: "container",
      container_url: "http://192.168.1.50:8080",
      container_api_token: "tok-123",
      fallback_to_cloud: "1",
      agua_email: "user@example.com",
      agua_password: "secret",
    };
    pm.container.configure(pm.prefs.container_url, pm.prefs.container_api_token);

    // Simule un smartphone provisoirement en fallback puis retour sur LAN (conteneur joignable)
    pm.mode = "fallback";
    const pingSpy = vi.spyOn(pm.container, "pingHealth").mockResolvedValue({ ok: true, data: { status: "healthy", version: "0.0.9" } });
    const reqSpy = vi.spyOn(pm.container, "request").mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ latest: { status_code: 5, temp_ambient: 20 }, settings: {} }),
    });
    const aguaReadSpy = vi.spyOn(pm.agua, "readBuffer");
    const aguaWriteSpy = vi.spyOn(pm.agua, "writeRegistersBatch");
    const aguaLoginSpy = vi.spyOn(pm.agua, "loginAndDiscover");
    const weatherSpy = vi.spyOn(pm.weather, "fetchCurrent");

    await pm.getLatest();
    await pm.sendCommandBatch([{ reg_key: "temp_amb_setpoint", value: 21 }]);
    await pm.testConnection();

    expect(pm.getMode()).toBe("container");
    expect(pingSpy).toHaveBeenCalled();
    expect(reqSpy).toHaveBeenCalledWith("/api/latest");
    expect(reqSpy).toHaveBeenCalledWith("/api/command", expect.objectContaining({ method: "POST" }));
    expect(reqSpy).toHaveBeenCalledWith("/api/test-connection", expect.objectContaining({ method: "POST" }));
    expect(aguaReadSpy).not.toHaveBeenCalled();
    expect(aguaWriteSpy).not.toHaveBeenCalled();
    expect(aguaLoginSpy).not.toHaveBeenCalled();
    expect(weatherSpy).not.toHaveBeenCalled();
  });

  it("bascule sur la géolocalisation IP en contexte HTTP non sécurisé ou sans GPS", async () => {
    const pm = new ProviderManager();
    pm.mode = "standalone";
    const ipSpy = vi.spyOn(pm.weather, "geolocateByIp").mockResolvedValue({
      lat: 48.8566,
      lon: 2.3522,
      city: "Paris",
      source: "ip",
    });

    const pos = await pm.getCurrentPosition();
    expect(ipSpy).toHaveBeenCalledTimes(1);
    expect(pos).toEqual({ lat: 48.8566, lon: 2.3522, city: "Paris", source: "ip" });
  });

  it("normalise l'URL conteneur sans schéma http:// et bascule standalone -> container via saveSettings", async () => {
    const pm = new ProviderManager();
    pm.prefs = { app_mode: "standalone" };
    await pm.resolveActiveMode();
    expect(pm.isContainerActive()).toBe(false);

    const pingSpy = vi.spyOn(pm.container, "pingHealth").mockResolvedValue({
      ok: true,
      data: { status: "healthy", version: "0.0.9" },
    });

    const res = await pm.saveSettings({
      app_mode: "container",
      container_url: "192.168.1.50:8080/",
      container_api_token: "tok-mob",
    });

    expect(pm.container.baseUrl).toBe("http://192.168.1.50:8080");
    expect(res.mode).toBe("container");
    expect(pm.isContainerActive()).toBe(true);
    pingSpy.mockRestore();
  });

  it("mémorise la première synchronisation conteneur (hasEverSyncedContainer) même après retour en standalone", async () => {
    const pm = new ProviderManager();
    pm.prefs = { app_mode: "standalone" };
    await pm.resolveActiveMode();
    expect(pm.hasEverSyncedContainer()).toBe(false);

    const pingSpy = vi.spyOn(pm.container, "pingHealth").mockResolvedValue({
      ok: true,
      data: { status: "healthy", version: "0.0.9" },
    });
    await pm.saveSettings({
      app_mode: "container",
      container_url: "http://192.168.1.50:8080",
      container_api_token: "tok-mob",
    });
    expect(pm.prefs.container_ever_synced).toBe("1");
    expect(pm.hasEverSyncedContainer()).toBe(true);

    await pm.saveSettings({ app_mode: "standalone" });
    expect(pm.getMode()).toBe("standalone");
    expect(pm.hasEverSyncedContainer()).toBe(true);
    expect(pm.needsOnboarding()).toBe(false);
    pingSpy.mockRestore();
  });

  it("maintient weather_direct.js actif hors conteneur (standalone/demo) mais jamais en mode container", async () => {
    const pm = new ProviderManager();
    pm.prefs = { app_mode: "standalone", weather_lat: "48.8566", weather_lon: "2.3522" };
    await pm.resolveActiveMode();
    const wSpy = vi.spyOn(pm.weather, "fetchCurrent").mockResolvedValue({
      weather_temp_ext: 8.5,
      weather_humidity: 70,
      weather_wind_kmh: 12,
      forecast_daily_means: [8.0, 7.5],
      forecast_daily_mins: [4.0, 3.5],
      forecast_daily_maxs: [12.0, 11.5],
      forecast_daily_dates: ["2026-11-28", "2026-11-29"],
    });
    vi.spyOn(pm.agua, "readBuffer").mockResolvedValue({ 8: 5, 103: 20 });

    await pm.getLatest();
    expect(wSpy).toHaveBeenCalledTimes(1);

    wSpy.mockClear();
    pm.mode = "container";
    pm.prefs.app_mode = "container";
    pm.container.configure("http://192.168.1.50:8080", "tok-123");
    vi.spyOn(pm.container, "request").mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ latest: { status_code: 5, temp_ambient: 20 }, settings: {} }),
    });
    await pm.loadDashboard("24h");
    await pm.getLatest();
    expect(wSpy).not.toHaveBeenCalled();
  });

  it("expose les endpoints Lot 2 (prévisions 7j, secondary_override, énergie/légal, maintenance) en mode container", async () => {
    const pm = new ProviderManager();
    pm.mode = "container";
    pm.prefs = { app_mode: "container" };
    pm.container.configure("http://192.168.1.50:8080", "tok-123");
    const reqSpy = vi.spyOn(pm.container, "request").mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ status: "ok" }),
    });

    await pm.getPelletForecast();
    await pm.setSecondaryOverride("2026-11-28", true);
    await pm.getAdvisorEnergyLegal();
    await pm.getMaintenanceEvents();
    await pm.addMaintenanceEvent({ appliance_scope: "stove", event_type: "sweep" });
    await pm.deleteMaintenanceEvent(12);
    await pm.recalibrateThermalModel();

    const calledPaths = reqSpy.mock.calls.map((c) => c[0]);
    expect(calledPaths).toEqual([
      "/api/pellets/forecast",
      "/api/pellets/secondary-override",
      "/api/advisor/energy-legal",
      "/api/maintenance/events",
      "/api/maintenance/events",
      "/api/maintenance/events/12",
      "/api/advisor/recalibrate-thermal",
    ]);
  });

  it("vérifie la disponibilité d'un APK Android via le conteneur ou directement sur GitHub", async () => {
    // 1. Mode container : interroge /api/system/mobile-app/android
    const pmCont = new ProviderManager();
    pmCont.mode = "container";
    pmCont.prefs = { app_mode: "container" };
    pmCont.container.configure("http://192.168.1.50:8080", "tok-123");
    const reqSpy = vi.spyOn(pmCont.container, "request").mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({
        status: "ok",
        requested_channel: "next",
        resolved_channel: "next",
        apk_version: "2.1.0",
        server_version: "2.1.0",
        asset_name: "StoveCockpit-next.apk",
        size_bytes: 10485760,
        download_url: "https://github.com/malexxx/Stove-Cockpit/releases/download/next-prerelease/StoveCockpit-next.apk",
        html_url: "https://github.com/malexxx/Stove-Cockpit/releases/tag/next-prerelease",
        is_debug: false,
        fallback_used: false,
      }),
    });
    const contRes = await pmCont.checkAndroidApk({ channel: "next" });
    expect(reqSpy).toHaveBeenCalledWith("/api/system/mobile-app/android?channel=next", expect.any(Object));
    expect(contRes.asset_name).toBe("StoveCockpit-next.apk");
    expect(contRes.update_available).toBe(true);
    reqSpy.mockRestore();

    // 2. Mode standalone sans conteneur : interroge directement GitHub Releases API
    const pmStand = new ProviderManager();
    pmStand.mode = "standalone";
    pmStand.prefs = { app_mode: "standalone" };
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({
        tag_name: "main-prerelease",
        name: "Stove Cockpit v9.9.9 (main build)",
        html_url: "https://github.com/malexxx/Stove-Cockpit/releases/tag/main-prerelease",
        assets: [
          {
            name: "StoveCockpit-main-debug.apk",
            size: 11000000,
            browser_download_url: "https://github.com/malexxx/Stove-Cockpit/releases/download/main-prerelease/StoveCockpit-main-debug.apk",
          },
          {
            name: "StoveCockpit-main.apk",
            size: 9800000,
            browser_download_url: "https://github.com/malexxx/Stove-Cockpit/releases/download/main-prerelease/StoveCockpit-main.apk",
          },
        ],
      }),
    });
    const standRes = await pmStand.checkAndroidApk({ channel: "main" });
    expect(standRes.status).toBe("ok");
    expect(standRes.asset_name).toBe("StoveCockpit-main.apk");
    expect(standRes.apk_version).toBe("9.9.9");
    expect(standRes.update_available).toBe(true);
    fetchSpy.mockRestore();
  });

  it("envoie le payload JSON dans testConnection et formate les erreurs 422 sans jamais afficher [object Object]", async () => {
    const pm = new ProviderManager();
    pm.mode = "container";
    pm.prefs = { app_mode: "container" };
    pm.container.configure("http://192.168.1.50:1221", "tok-123");

    const reqSpy = vi.spyOn(pm.container, "request").mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: async () => ({ status: "ok", mode: "agua_cloud" }),
    });
    const resOk = await pm.testConnection({
      comm_mode: "agua_cloud",
      agua_brand: "nobis",
      agua_email: "user@example.com",
      agua_password: "secret",
    });
    expect(resOk.status).toBe("ok");
    expect(reqSpy).toHaveBeenCalledWith(
      "/api/test-connection",
      expect.objectContaining({
        method: "POST",
        body: expect.objectContaining({
          comm_mode: "agua_cloud",
          agua_email: "user@example.com",
        }),
      }),
    );

    reqSpy.mockResolvedValueOnce({
      ok: false,
      status: 422,
      json: async () => ({
        detail: [{ type: "missing", loc: ["body", "agua_email"], msg: "Field required" }],
      }),
    });
    let capturedMsg = "";
    try {
      await pm.testConnection({ comm_mode: "agua_cloud" });
    } catch (e) {
      capturedMsg = e.message;
    }
    expect(capturedMsg).toContain("Field required");
    expect(capturedMsg).not.toContain("[object Object]");
    reqSpy.mockRestore();
  });

  it("réutilise une connexion SSE active identique et ferme proprement sur closeSse", () => {
    const origES = globalThis.EventSource;
    const instances = [];
    class MockEventSource {
      constructor(url) {
        this.url = url;
        this.readyState = 1;
        this.closed = false;
        instances.push(this);
      }
      close() {
        this.readyState = 2;
        this.closed = true;
      }
    }
    globalThis.EventSource = MockEventSource;
    try {
      const pm = new ProviderManager();
      pm.mode = "container";
      pm.container.configure("http://192.168.1.50:1221", "tok-sse");
      const src1 = pm.container.openSse(() => {});
      const src2 = pm.container.openSse(() => {});
      expect(instances).toHaveLength(1);
      expect(src2).toBe(src1);
      expect(src1.closed).toBe(false);

      pm.container.closeSse();
      expect(src1.closed).toBe(true);
      expect(pm.container.sseSource).toBeNull();
    } finally {
      globalThis.EventSource = origES;
    }
  });
});
