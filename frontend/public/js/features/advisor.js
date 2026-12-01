// =============================================================================
// FEATURE COPILOTE / CONSEILS (100 % LECTURE SEULE, CONTENEUR UNIQUEMENT)
// =============================================================================

let _advisorNotifPrefsCache = [];

function toggleAdvisorSettingsDrawer() {
  const drawer = document.getElementById("advisor-settings-drawer");
  if (!drawer) return;
  drawer.classList.toggle("hidden");
  if (!drawer.classList.contains("hidden")) {
    loadAdvisorProfiles();
  }
}

async function loadAdvisorTab() {
  if (!window.stoveProvider?.isContainerActive?.()) return;
  const trimPelletInp = document.getElementById("inst-trim-pellet");
  if (trimPelletInp && document.activeElement !== trimPelletInp && typeof getRegVal === "function") {
    trimPelletInp.value = getRegVal("trim_pellet_pct", 0);
  }
  const trimExhaustInp = document.getElementById("inst-trim-exhaust");
  if (trimExhaustInp && document.activeElement !== trimExhaustInp && typeof getRegVal === "function") {
    trimExhaustInp.value = getRegVal("trim_exhaust_pct", 0);
  }
  if (typeof renderPelletQuality === "function") renderPelletQuality(latestData);
  if (typeof renderExhaustQuality === "function") renderExhaustQuality(latestData);
  await Promise.allSettled([
    loadAdvisorCards(),
    loadAdvisorChronoAudit(),
    loadAdvisorZones(),
    loadAdvisorEnergyLegal(),
    loadAdvisorHealth(),
    runAdvisorWhatIf(),
  ]);
}

async function loadAdvisorProfiles() {
  const pm = window.stoveProvider;
  if (!pm?.isContainerActive?.()) return;
  try {
    const [hpRes, secRes, notifRes] = await Promise.all([
      pm.getHouseProfile(),
      pm.getSecondaryHeatingProfile(),
      pm.getNotificationPreferences(),
    ]);
    const hp = hpRes?.house_profile || {};
    const sec = secRes?.secondary_heating || {};
    _advisorNotifPrefsCache = notifRes?.preferences || [];

    const az = document.getElementById("adv-hp-azimuth");
    if (az && hp.solar_azimuth_deg !== undefined) az.value = hp.solar_azimuth_deg;
    const sm = document.getElementById("adv-hp-sensor-mode");
    if (sm && hp.temp_sensor_mode) sm.value = hp.temp_sensor_mode;
    const sw = document.getElementById("adv-hp-sweeps");
    if (sw && hp.sweeps_per_year_required !== undefined) sw.value = String(hp.sweeps_per_year_required);
    const tp = document.getElementById("adv-hp-tempo");
    if (tp) tp.checked = Boolean(hp.tempo_enabled);

    const en = document.getElementById("adv-sec-energy");
    if (en && sec.energy_type) en.value = sec.energy_type;
    const sub = document.getElementById("adv-sec-subtype");
    if (sub && sec.subtype) sub.value = sec.subtype;
    const tf = document.getElementById("adv-sec-tariff");
    if (tf && sec.tariff_plan) tf.value = sec.tariff_plan;
    const pr = document.getElementById("adv-sec-price");
    if (pr && sec.unit_price_eur !== undefined) pr.value = sec.unit_price_eur;
    const sb = document.getElementById("adv-sec-setback");
    if (sb && sec.setback_temp_c !== undefined) sb.value = sec.setback_temp_c;
    const sc = document.getElementById("adv-sec-scope");
    if (sc && sec.coverage_scope) sc.value = sec.coverage_scope;

    renderAdvisorNotifPrefs();
  } catch (e) {
    console.warn("[Advisor] Chargement profils impossible :", e);
  }
}

function renderAdvisorNotifPrefs() {
  const box = document.getElementById("adv-notif-prefs-grid");
  if (!box) return;
  box.innerHTML = _advisorNotifPrefsCache
    .map((p) => {
      const checked = p.push_enabled ? "checked" : "";
      return `
        <label class="flex items-center justify-between gap-2 bg-gray-900/90 border border-gray-800 rounded-lg px-2.5 py-1.5 cursor-pointer">
          <span class="truncate text-gray-200">${escapeHtml(p.category)}</span>
          <input type="checkbox" data-adv-notif-cat="${escapeHtml(p.category)}" ${checked}
            class="rounded bg-gray-950 border-gray-700" />
        </label>
      `;
    })
    .join("");
}

async function saveAdvisorHouseProfile() {
  const pm = window.stoveProvider;
  if (!pm) return;
  try {
    await pm.saveHouseProfile({
      solar_azimuth_deg: Number(document.getElementById("adv-hp-azimuth")?.value ?? 0),
      temp_sensor_mode: document.getElementById("adv-hp-sensor-mode")?.value || "round",
      sweeps_per_year_required: Number(document.getElementById("adv-hp-sweeps")?.value ?? 1),
      tempo_enabled: Boolean(document.getElementById("adv-hp-tempo")?.checked),
    });
    showToast("🏠 Profil logement enregistré !");
  } catch (e) {
    showToast("Erreur profil logement : " + e.message, true);
  }
}

async function saveAdvisorSecondaryHeating() {
  const pm = window.stoveProvider;
  if (!pm) return;
  try {
    await pm.saveSecondaryHeatingProfile({
      energy_type: document.getElementById("adv-sec-energy")?.value || "gas",
      subtype: document.getElementById("adv-sec-subtype")?.value || "condensing_92_pcs",
      tariff_plan: document.getElementById("adv-sec-tariff")?.value || "cre_prvg",
      unit_price_eur: Number(document.getElementById("adv-sec-price")?.value ?? 0.169),
      setback_temp_c: Number(document.getElementById("adv-sec-setback")?.value ?? 17.0),
      coverage_scope: document.getElementById("adv-sec-scope")?.value || "shared",
    });
    showToast("🔥 Chauffage secondaire enregistré !");
    await loadAdvisorEnergyLegal();
  } catch (e) {
    showToast("Erreur chauffage secondaire : " + e.message, true);
  }
}

async function saveAdvisorNotifications() {
  const pm = window.stoveProvider;
  if (!pm) return;
  const inputs = document.querySelectorAll("[data-adv-notif-cat]");
  const byCat = Object.fromEntries(_advisorNotifPrefsCache.map((p) => [p.category, p]));
  const preferences = Array.from(inputs).map((el) => {
    const cat = el.getAttribute("data-adv-notif-cat");
    const prev = byCat[cat] || {};
    return {
      category: cat,
      push_enabled: Boolean(el.checked),
      ui_feed_enabled: Boolean(prev.ui_feed_enabled ?? 1),
      cooldown_hours: Number(prev.cooldown_hours ?? 24),
    };
  });
  if (preferences.length === 0) return;
  try {
    const res = await pm.saveNotificationPreferences({ preferences });
    _advisorNotifPrefsCache = res?.preferences || preferences;
    showToast("🔔 Préférences de notifications enregistrées !");
  } catch (e) {
    showToast("Erreur notifications : " + e.message, true);
  }
}

async function loadAdvisorCards() {
  const box = document.getElementById("advisor-cards-list");
  if (!box || !window.stoveProvider?.getAdvisorCards) return;
  try {
    const res = await window.stoveProvider.getAdvisorCards();
    const cards = res?.cards || [];
    if (cards.length === 0) {
      box.innerHTML = `<div class="text-gray-400">Aucune action prioritaire en attente.</div>`;
      return;
    }
    box.innerHTML = cards
      .map(
        (c) => `
          <div class="bg-gray-950/70 border border-gray-800 rounded-xl p-3 flex flex-col sm:flex-row sm:items-center justify-between gap-2.5">
            <div class="space-y-1">
              <div class="font-bold text-white">${escapeHtml(c.title)}</div>
              <div class="text-[11px] text-gray-300">${escapeHtml(c.summary)}</div>
              ${c.menu_path ? `<div class="text-[10px] font-mono text-indigo-300">${escapeHtml(c.menu_path)}</div>` : ""}
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
              <button type="button" onclick="actAdvisorCard('${escapeHtml(c.card_id)}', 'applied')"
                class="px-2.5 py-1 rounded bg-emerald-800/80 hover:bg-emerald-700 text-emerald-100 text-[11px] font-semibold cursor-pointer">
                Appliqué
              </button>
              <button type="button" onclick="actAdvisorCard('${escapeHtml(c.card_id)}', 'dismissed')"
                class="px-2.5 py-1 rounded bg-gray-800 hover:bg-gray-700 text-gray-300 text-[11px] font-semibold cursor-pointer">
                Ignorer 7 j
              </button>
            </div>
          </div>
        `,
      )
      .join("");
  } catch (e) {
    box.innerHTML = `<div class="text-rose-400">Erreur chargement conseils : ${escapeHtml(e.message)}</div>`;
  }
}

async function actAdvisorCard(cardId, status) {
  if (!window.stoveProvider?.postAdvisorCardAction) return;
  try {
    await window.stoveProvider.postAdvisorCardAction(cardId, status);
    await loadAdvisorCards();
    showToast(status === "applied" ? "✅ Conseil marqué comme appliqué" : "⏭️ Conseil masqué 7 jours");
  } catch (e) {
    showToast("Erreur action conseil : " + e.message, true);
  }
}

async function loadAdvisorChronoAudit() {
  const box = document.getElementById("advisor-chrono-audit-box");
  if (!box || !window.stoveProvider?.getAdvisorChronoAudit) return;
  try {
    const res = await window.stoveProvider.getAdvisorChronoAudit();
    const findings = res?.findings || [];
    const findingsHtml = findings.length
      ? findings.map((f) => `<div class="p-2 rounded-lg bg-amber-950/60 border border-amber-700/60 text-amber-200">${escapeHtml(f.message)}</div>`).join("")
      : `<div class="text-emerald-300 text-[11px]">Aucune anomalie détectée sur la configuration Chrono / Comfort Clima.</div>`;
    box.innerHTML = `
      <div class="text-[11px] text-gray-400">Mode sonde configuré : <b class="text-gray-200">${escapeHtml(res?.temp_sensor_mode || "round")}</b></div>
      ${findingsHtml}
    `;
  } catch (e) {
    box.innerHTML = `<div class="text-rose-400">${escapeHtml(e.message)}</div>`;
  }
}

async function loadAdvisorZones() {
  const zBox = document.getElementById("advisor-zones-box");
  const mBox = document.getElementById("advisor-menu-guides-box");
  if (!window.stoveProvider?.getAdvisorZones) return;
  try {
    const res = await window.stoveProvider.getAdvisorZones();
    if (zBox) {
      const sm = res?.salon_model || {};
      const pre = sm.preheat_table_min || {};
      const preTxt = pre["0"] !== undefined ? `Préchauffage 17,5→20°C : -5°C=${pre["-5"]}m · 0°C=${pre["0"]}m · +5°C=${pre["5"]}m` : "";
      const modelHtml = sm.tau_slow_h
        ? `<div class="bg-gray-950/70 border border-gray-800 rounded-lg p-2 space-y-1">
             <div class="flex items-center justify-between text-[11px]">
               <span class="font-semibold text-sky-300">Inertie ${escapeHtml(sm.inertia_label || "--")}</span>
               <span class="font-mono text-[10px] text-gray-400">${escapeHtml(sm.model_type || "2R2C")} · RMSE ${sm.rmse_c ?? "--"} °C</span>
             </div>
             <div class="text-[11px] text-gray-300">τ_slow=${sm.tau_slow_h} h · τ_fast=${sm.tau_fast_h ?? "--"} h · H_eff=${sm.h_eff_w_k ?? "--"} W/K</div>
             ${preTxt ? `<div class="text-[10px] text-gray-400">${escapeHtml(preTxt)}</div>` : ""}
           </div>`
        : "";
      const cardsHtml = `<div class="grid grid-cols-3 gap-2">${(res?.zones || [])
        .map(
          (z) => `
            <div class="bg-gray-950/70 border border-gray-800 rounded-lg p-2 text-center">
              <div class="text-[10px] text-gray-400">${escapeHtml(z.zone)}</div>
              <div class="font-bold text-white">${z.temp_c ?? "--"} °C</div>
              <div class="text-[10px] text-sky-300">Cons. ${z.setpoint_c ?? "--"} °C</div>
              <div class="text-[10px] text-gray-400">τ=${z.tau_h ?? "--"}h · ${z.rate_c_per_h != null ? `${z.rate_c_per_h}°C/h` : "--"}</div>
            </div>
          `,
        )
        .join("")}</div>`;
      const adviceHtml = res?.balancing_advice
        ? `<div class="bg-indigo-950/50 border border-indigo-800/60 rounded-lg p-2 text-[11px] text-indigo-200">${escapeHtml(res.balancing_advice)}</div>`
        : "";
      zBox.innerHTML = `${modelHtml}${cardsHtml}${adviceHtml}`;
    }
    if (mBox) {
      mBox.innerHTML = (res?.menu_guides || [])
        .map(
          (g) => `
            <div class="bg-gray-950/60 border border-gray-800 rounded-lg p-2">
              <div class="font-semibold text-gray-200">${escapeHtml(g.topic)}</div>
              <div class="font-mono text-[10px] text-indigo-300">${escapeHtml(g.menu_path)}</div>
              <div class="text-gray-400">${escapeHtml(g.guidance)}</div>
            </div>
          `,
        )
        .join("");
    }
  } catch (e) {
    if (zBox) zBox.innerHTML = `<div class="text-rose-400">${escapeHtml(e.message)}</div>`;
  }
}

async function triggerAdvisorThermalRecalibrate() {
  if (!window.stoveProvider?.recalibrateThermalModel) return;
  try {
    showToast("🔄 Recalibration 2R2C & 3 zones en cours...");
    await window.stoveProvider.recalibrateThermalModel();
    await loadAdvisorZones();
    showToast("✅ Modèle thermique 2R2C et équilibrage 3 zones mis à jour !");
  } catch (e) {
    showToast("Erreur recalibration 2R2C : " + e.message, true);
  }
}

async function loadAdvisorEnergyLegal() {
  const box = document.getElementById("advisor-energy-legal-box");
  const tempoPill = document.getElementById("advisor-tempo-pill");
  if (!box || !window.stoveProvider?.getAdvisorEnergyLegal) return;
  try {
    const res = await window.stoveProvider.getAdvisorEnergyLegal();
    const arb = res?.arbitrage || {};
    const nobis = arb.nobis || {};
    const sec = arb.secondary || {};
    const legal = res?.legal_compliance || {};
    const batches = res?.pellet_batches || [];
    const events = res?.maintenance_events || [];

    if (tempoPill && res?.tempo) {
      const col = String(res.tempo.today_color || "UNKNOWN");
      tempoPill.textContent = `Tempo : ${col}${res.tempo.is_red_tomorrow ? " (Demain ROUGE !)" : ""}`;
    }

    const secCostTxt = sec.cents_per_kwh_th != null ? `${sec.cents_per_kwh_th} c€/kWh` : "--";
    const bivHtml = sec.t_biv_c != null ? `<div class="text-[11px] text-sky-300">Température de bivalence PAC T_biv : <b>${sec.t_biv_c} °C</b> (COP_eq = ${sec.cop_eq})</div>` : "";
    const obsHtml = (legal.obligations || []).map((ob) => {
      const cls = ob.status === "OK" ? "text-emerald-300" : (ob.status === "not_applicable" ? "text-gray-400" : "text-amber-300");
      return `<div class="bg-gray-950/60 border border-gray-800 rounded-lg p-2">
        <div class="flex items-center justify-between gap-2">
          <span class="font-semibold text-white">${escapeHtml(ob.label)}</span>
          <span class="font-mono text-[10px] ${cls}">${escapeHtml(ob.status)}</span>
        </div>
        <div class="text-[11px] text-gray-300">${escapeHtml(ob.summary)}</div>
        <div class="text-[10px] text-gray-500">${escapeHtml(ob.decree_ref)}</div>
      </div>`;
    }).join("");

    const batchesHtml = batches.map((b) => `
      <tr class="border-t border-gray-800/80">
        <td class="py-1 pr-2 font-semibold text-white">${escapeHtml(b.label)}</td>
        <td class="py-1 pr-2 font-mono">${b.k_intrinsic}</td>
        <td class="py-1 pr-2 font-mono">${b.kg_per_dju_costic ?? "--"}</td>
        <td class="py-1 font-mono">${b.cents_per_kwh_useful} c€</td>
      </tr>
    `).join("");

    const eventsHtml = events.slice(0, 6).map((ev) => `
      <div class="flex items-center justify-between gap-2 text-[11px] bg-gray-950/50 border border-gray-800/80 rounded px-2 py-1">
        <span>${escapeHtml(ev.appliance_scope)} · <b>${escapeHtml(ev.event_type)}</b> ${ev.pro_name ? `(${escapeHtml(ev.pro_name)})` : ""}</span>
        <button type="button" onclick="removeAdvisorMaintenanceEvent(${Number(ev.id)})"
          class="text-rose-400 hover:text-rose-300 cursor-pointer">Suppr.</button>
      </div>
    `).join("");

    box.innerHTML = `
      <div class="grid grid-cols-1 sm:grid-cols-3 gap-2">
        <div class="bg-gray-950/70 border border-gray-800 rounded-lg p-2.5">
          <div class="text-[10px] text-gray-400">Coût utile Nobis A10 vs Appoint</div>
          <div class="font-bold text-emerald-300 text-sm">${nobis.cents_per_kwh_th ?? "--"} c€ vs ${secCostTxt}</div>
          ${bivHtml}
        </div>
        <div class="bg-gray-950/70 border border-gray-800 rounded-lg p-2.5">
          <div class="text-[10px] text-gray-400">Économies cumulées (Saison / 30 j)</div>
          <div class="font-bold text-white text-sm">${arb.savings_eur_season ?? 0} € <span class="text-[11px] text-gray-400">(${arb.savings_eur_30d ?? 0} €/30j)</span></div>
          <div class="text-[11px] text-gray-400">${arb.secondary_units_saved_season ?? 0} ${escapeHtml(arb.secondary_unit_label || "")} épargnés</div>
        </div>
        <div class="bg-gray-950/70 border border-gray-800 rounded-lg p-2.5">
          <div class="text-[10px] text-gray-400">Bilan carbone évité</div>
          <div class="font-bold text-sky-300 text-sm">${arb.co2_saved_kg_season ?? 0} kg CO₂e</div>
          <div class="text-[10px] text-gray-400">Tonnage depuis ramonage : ${legal.total_kg_since_last_sweep ?? 0} / ${legal.sweep_tonnage_warn_kg ?? 2200} kg</div>
        </div>
      </div>
      <div class="space-y-1.5">${obsHtml}</div>
      <div>
        <div class="font-semibold text-gray-200 mb-1">Comparatif objectif des lots de granulés</div>
        <table class="w-full text-left text-[11px]">
          <thead class="text-gray-400"><tr><th>Lot</th><th>k_intrinsic</th><th>kg/DJU</th><th>c€/kWh</th></tr></thead>
          <tbody>${batchesHtml}</tbody>
        </table>
      </div>
      ${eventsHtml ? `<div class="space-y-1"><div class="font-semibold text-gray-200">Dernières interventions enregistrées</div>${eventsHtml}</div>` : ""}
    `;
  } catch (e) {
    box.innerHTML = `<div class="text-rose-400">${escapeHtml(e.message)}</div>`;
  }
}

async function addAdvisorMaintenanceEvent(evt) {
  if (evt) evt.preventDefault();
  if (!window.stoveProvider?.addMaintenanceEvent) return;
  try {
    await window.stoveProvider.addMaintenanceEvent({
      appliance_scope: document.getElementById("adv-maint-scope")?.value || "stove",
      event_type: document.getElementById("adv-maint-type")?.value || "sweep",
      pro_name: document.getElementById("adv-maint-pro")?.value?.trim() || null,
      certificate_ref: document.getElementById("adv-maint-cert")?.value?.trim() || null,
    });
    showToast("✅ Intervention enregistrée dans le carnet légal !");
    await Promise.allSettled([loadAdvisorEnergyLegal(), loadAdvisorCards(), loadAdvisorHealth()]);
  } catch (e) {
    showToast("Erreur enregistrement entretien : " + e.message, true);
  }
}

async function removeAdvisorMaintenanceEvent(eventId) {
  if (!window.stoveProvider?.deleteMaintenanceEvent) return;
  try {
    await window.stoveProvider.deleteMaintenanceEvent(eventId);
    showToast("🗑️ Intervention supprimée");
    await Promise.allSettled([loadAdvisorEnergyLegal(), loadAdvisorCards(), loadAdvisorHealth()]);
  } catch (e) {
    showToast("Erreur suppression : " + e.message, true);
  }
}

async function loadAdvisorHealth() {
  const box = document.getElementById("advisor-health-box");
  const pill = document.getElementById("advisor-health-pill");
  if (!box || !window.stoveProvider?.getAdvisorHealth) return;
  try {
    const res = await window.stoveProvider.getAdvisorHealth();
    const overall = String(res?.overall_state || "OK");
    if (pill) {
      pill.textContent = `État : ${overall}`;
    }
    const sieg = res?.siegert || {};
    const precs = res?.precursors || [];
    const precsHtml = precs
      .map((p) => {
        const st = String(p.state || "OK");
        const stCls = st === "CRITICAL" ? "text-rose-300" : (st === "WARNING" ? "text-amber-300" : (st === "WATCH" ? "text-sky-300" : "text-emerald-300"));
        const rulTxt = p.rul_days != null ? ` · RUL ~${p.rul_days} j` : "";
        return `
          <div class="bg-gray-950/60 border border-gray-800 rounded-lg p-2">
            <div class="flex items-center justify-between gap-2">
              <span class="font-semibold text-white">${escapeHtml(p.family)}</span>
              <span class="font-mono text-[10px] ${stCls}">${escapeHtml(st)}${escapeHtml(rulTxt)}</span>
            </div>
            <div class="text-[11px] text-gray-400">${escapeHtml(p.advice)}</div>
          </div>
        `;
      })
      .join("");
    box.innerHTML = `
      <div class="grid grid-cols-1 sm:grid-cols-3 gap-2">
        <div class="bg-gray-950/70 border border-gray-800 rounded-lg p-2.5">
          <div class="text-[10px] text-gray-400">Indice K_aero compensé vent</div>
          <div class="font-bold text-white text-sm">${res?.k_aero ?? "--"} <span class="text-[10px] text-gray-400">(base ${res?.baseline_kaero ?? "--"})</span></div>
          <div class="text-[10px] text-gray-400">c_w=${res?.wind_quad_coeff ?? 0} · tempêtes masquées=${res?.storm_days_masked ?? 0} j</div>
        </div>
        <div class="bg-gray-950/70 border border-gray-800 rounded-lg p-2.5">
          <div class="text-[10px] text-gray-400">Pertes sensibles Siegert (indicatif)</div>
          <div class="font-bold text-amber-300 text-sm">${sieg.loss_dry_pct ?? "--"} % <span class="text-[10px] text-gray-400">(BImSchV ${sieg.loss_bimschv_pct ?? "--"} %)</span></div>
          <div class="text-[10px] text-gray-400">Surconso est. : ${sieg.extra_kg_per_year_est ?? 0} kg/an (${sieg.extra_eur_per_year_est ?? 0} €/an)</div>
        </div>
        <div class="bg-gray-950/70 border border-gray-800 rounded-lg p-2.5">
          <div class="text-[10px] text-gray-400">Projection RUL &amp; Sondes 24h</div>
          <div class="font-bold text-sky-300 text-sm">${res?.min_rul_days != null ? `~${res.min_rul_days} j` : "Sain (> 365 j)"}</div>
          <div class="text-[10px] text-gray-400">Glitches 32768 (24h) : ${res?.sensor_glitches_24h ?? 0}</div>
        </div>
      </div>
      <div class="grid grid-cols-1 md:grid-cols-2 gap-2">${precsHtml}</div>
    `;
  } catch (e) {
    box.innerHTML = `<div class="text-rose-400">${escapeHtml(e.message)}</div>`;
  }
}

async function runAdvisorWhatIf() {
  const box = document.getElementById("advisor-whatif-results");
  if (!box || !window.stoveProvider?.postAdvisorWhatIf) return;
  const deltaEl = document.getElementById("adv-wi-delta");
  const rawDelta = Number(deltaEl?.value ?? 0);
  if (!Number.isFinite(rawDelta) || rawDelta < -5 || rawDelta > 5) {
    const errMsg = "Indiquez un écart relatif ΔT entre -5 °C et +5 °C (ex : -1 ou +1).";
    if (typeof showToast === "function") showToast(errMsg, true);
    box.innerHTML = `<div class="text-amber-300">${escapeHtml(errMsg)}</div>`;
    return;
  }
  const fanRaw = Number(document.getElementById("adv-wi-fan")?.value ?? 8);
  const fanSpeed = Number.isFinite(fanRaw) ? Math.max(0, Math.min(8, Math.round(fanRaw))) : 8;
  try {
    const res = await window.stoveProvider.postAdvisorWhatIf({
      setpoint_delta_c: rawDelta,
      mode: document.getElementById("adv-wi-mode")?.value || "chrono",
      fan_front_speed: fanSpeed,
      days: 7,
    });
    const g = res?.gauges || {};
    box.innerHTML = `
      <div class="grid grid-cols-2 sm:grid-cols-4 gap-1.5 bg-gray-950/70 border border-gray-800 rounded-lg p-2">
        <div><span class="text-gray-400 block text-[10px]">Granulés / sem.</span><b class="text-white">${g.pellets_kg_week ?? "--"} kg</b></div>
        <div><span class="text-gray-400 block text-[10px]">Coût / sem.</span><b class="text-emerald-300">${g.cost_eur_week ?? "--"} €</b></div>
        <div><span class="text-gray-400 block text-[10px]">Allumages / j</span><b class="text-sky-300">${g.ignitions_per_day ?? "--"}</b></div>
        <div><span class="text-gray-400 block text-[10px]">Élec. / Confort</span><b class="text-amber-300">${g.elec_kwh_day ?? "--"} kWh · ${g.comfort_pct ?? "--"}%</b></div>
      </div>
    `;
  } catch (e) {
    box.innerHTML = `<div class="text-rose-400">${escapeHtml(e.message)}</div>`;
  }
}
