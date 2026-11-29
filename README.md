# 🔥 Stove Cockpit (v2.0.1)

> **Cockpit universel Tri-Arc, métrologie IMQ, inertie thermique 2R2C, supervision prédictive et domotique locale pour les poêles et chaudières Micronova Agua IOT (35+ marques) — Architecture spécialisée Nobis A10.**

**Stove Cockpit** sépare clairement :
1. **L'application Frontend (`frontend/`)** — utilisable **immédiatement sans serveur** sur smartphone (Android `.aab`/`.apk`, iOS `.ipa`) ou navigateur en interrogeant directement le Cloud Agua IOT (**Mode Autonome / Repli 4G / Démo** avec client météo direct `weather_direct.js` isolé hors conteneur).
2. **Le Conteneur Compagnon « Mode + » (`backend/`)** — serveur Docker **100 % HTTP pur** (FastAPI + SQLite WAL `auto_vacuum=INCREMENTAL` + NumPy/SciPy) dédiant toute l'intelligence algorithmique côté serveur sans jamais modifier automatiquement l'EEPROM du poêle (Copilote **100 % lecture seule**, protection EEPROM *read-before-write* sur les commandes manuelles et préservation du **Mode Silence !**).

---

## ✨ Fonctionnalités par Mode

| Fonctionnalité | App Autonome / Repli 4G / Démo | Conteneur « Mode + » (`v2.0.1`) |
| :--- | :---: | :---: |
| Compatibilité **35+ marques Micronova Agua IOT** + Serveur personnalisé | ✅ | ✅ |
| **Cockpit Tri-Arc** adaptatif, modes Auto / Boost / Eco, alarme & sécurités | ✅ | ✅ |
| **Programmation Chrono** hebdomadaire (P1..P4) & Sync horloge RTC | ✅ | ✅ |
| **Météo locale Open-Meteo** (directe via `weather_direct.js` hors conteneur / centralisée côté serveur en Mode +) | ✅ | ✅ |
| **Métrologie gravimétrique IMQ** (`P0..P8`, ancre réserve `12 %` `k_intrinsic`, filtrage sentinelle `32768`) | — | ✅ |
| **Prévisions 7 jours COSTIC DJU** (Huber-Ridge bayésien + intervalles conformes WCP/ACI `[P10, P50, P90]`) | — | ✅ |
| **Inertie thermique 2R2C & 3 zones** ($\tau_{\text{slow}}$, Salon/SX/DX, détection fenêtre ouverte hivernale) | — | ✅ |
| **Supervision prédictive & Copilote** ($K_{\text{aero}}$ compensé vent coaxial Ø 80/130, Siegert, EWMA+CUSUM+RUL Theil-Sen, précurseurs `AL02..AL18`, What-If) | — | ✅ |
| **Arbitrage Énergétique & Carnet Légal Unifié** (Gaz/Fioul/Élec/PAC EN 14511 $T_{\text{biv}}$, EDF Tempo + garde CRE 2026-189, Décrets 2023-641 / 2009-649 / 2020-912) | — | ✅ |
| **Pont Matter** (UDP `5540`) + **Pont MQTT Home Assistant Auto-Discovery** (lecture seule) + **Webhooks escaladés** (`24h/72h/7j`) | — | ✅ |
| **Mode Silence !** temporisé et restauré 24/7 par le serveur + Passerelle UART locale | ⚠️ *Manuel* | ✅ |

---

## 🧠 Architecture Physique & Sécurité (`v2.0.1`)

- **Copilote 100 % lecture seule** : aucune routine analytique, prédictive, MQTT ou Copilote n'importe ou n'appelle `execute_register_write`. Les recommandations indiquent les chemins exacts de la télécommande Nobis A10.
- **Stockage SQLite WAL à rétention 3 étages** (`00h10` + `incremental_vacuum`) : trames brutes `30 j`, télémétrie typée `730 j`, agrégats 15 min (`telemetry_15m`) `5 ans`, résumés journaliers et carnet légal illimités.
- **Sécurité durcie (Bug Bounty vérifié)** :
  - Chiffrement Fernet AES-128-CBC + HMAC des secrets SQLite (`agua_password`, `container_api_token`, `mqtt_password`), transfert QR Code chiffré AES-256-GCM.
  - Validation **anti-SSRF** stricte sur Webhooks, Passerelle UART LAN, URLs Cloud Agua personnalisées et hôte/port **Broker MQTT**.
  - Protection anti-CSRF, CSP, bornage strict des schémas Pydantic v2, liste blanche sur `notification_preferences`, protection anti-injection pip (CWE-88) et anti-CSV injection (CWE-1236).

---

## 🏭 Marques Compatibles (Agua IOT)

Nobis-Fi, MCZ (`Easy Connect` / `Plus` / `Poêle`), TurboFonte, MyPiazzetta, MySuperior, EvaCalòr / PuntoFuoco, Jolly Mec, Klover, Ravelli Wi-Fi, Bronpi, Extraflame (`Total Control 3.0`), LAMINOX, Lorflam, Moretti Design, Nordic Fire 2.0, Alfaplam, Boreal, Darwin Evolution (Cola), Elcofire, Elfire, EOSS, Fontana Forni, Fonte Flamme, Globe-fire, GO HEAT, Karmek, My Corisit, Nina, Stufe a pellet Italia, Thermoflux, TS Smart, Wi-Phire, APP-O BIOEN (Unical), ainsi que tout serveur **Agua IOT personnalisé**.

---

## 🚀 Déploiement du Conteneur Compagnon (« Mode + »)

Le conteneur fonctionne en **HTTP pur** (port `8080`) pour une installation immédiate sur NAS / Raspberry Pi / serveur Linux (`OPENBLAS_NUM_THREADS=1`). Pour un accès distant depuis Internet, placez-le derrière votre reverse-proxy HTTPS (Nginx Proxy Manager, Traefik, Synology DSM, Caddy) ou un VPN (Tailscale / WireGuard).

```bash
cd backend
docker compose up -d
```

- Interface Web LAN : `http://<ip-serveur>:8080/`
- Pont Matter local : port UDP `5540`
- Pont MQTT Home Assistant (optionnel, lecture seule) : variables `MQTT_BROKER_HOST`, `MQTT_BROKER_PORT` (`1883`), `MQTT_USERNAME`, `MQTT_PASSWORD`
- Appairage mobile (« Option + ») : ouvrez **Paramètres → Option + / Appairage** sur l'interface web du conteneur pour scanner le QR Code ou copier l'URL et le **Jeton API (`X-API-Key`)**.

---

## 🛠️ Développement & Vérification

### Frontend (`frontend/`)
```bash
cd frontend
npm ci
npm test
npm run build
npx cap sync
```

### Backend (`backend/`)
```bash
cd backend
pip install -r requirements-dev.txt
OPENBLAS_NUM_THREADS=1 pytest -q --ignore=tests/test_ui_playwright.py tests
python server.py --host 0.0.0.0 --port 8080
```

---

## ⚖️ Avertissement & Licence

- **Avertissement** : projet communautaire indépendant, **non affilié à Nobis S.r.l., Micronova S.r.l. ou tout autre constructeur cité**. Les marques citées restent la propriété de leurs détenteurs respectifs.
- **Licence** : MIT.
