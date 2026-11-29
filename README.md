# 🔥 Stove Cockpit `v2.0.4`

### Transformez votre poêle à granulés Micronova / Agua IOT en chauffage intelligent, prédictif et pilotable à la voix — sans compromis sur la sécurité matérielle.

![Version](https://img.shields.io/badge/version-2.0.4-orange?style=for-the-badge)
![Architecture](https://img.shields.io/badge/Docker-amd64%20%7C%20arm64-2496ED?style=for-the-badge&logo=docker&logoColor=white)
![Matter](https://img.shields.io/badge/Matter-Local%20UDP%205540-00B4D8?style=for-the-badge)
![Home Assistant](https://img.shields.io/badge/Home%20Assistant-MQTT%20Auto--Discovery-41BDF5?style=for-the-badge&logo=homeassistant&logoColor=white)
![Hardware Safety](https://img.shields.io/badge/Copilote-100%25%20Lecture%20Seule-10B981?style=for-the-badge)
![License](https://img.shields.io/badge/Licence-MIT-slate?style=for-the-badge)

**Stove Cockpit** remplace les applications constructeurs limitées par un **cockpit unifié**, pensé autant pour le confort quotidien que pour l'ingénierie thermique :

- **Prêt en 30 secondes dès le premier lancement** grâce à l'**Assistant d'initialisation guidé** (ou **Mode Démo 2R2C** en 1 clic sans matériel).
- **Accessible partout** : en **Mode Autonome** directement depuis votre navigateur/PWA ou mobile vers le Cloud Agua IOT, ou enrichi par le **Conteneur Compagnon « Mode + »** sur Raspberry Pi / NAS / Mini-PC avec **repli 4G/5G automatique** hors de chez vous.
- **Sûr pour votre poêle** : les modules analytiques, le Copilote et le pont MQTT sont **strictement 100 % en lecture seule**, et chaque commande manuelle passe par un mécanisme *read-before-write* pour préserver la mémoire EEPROM Micronova.

---

## 💡 Ce que Stove Cockpit vous apporte au quotidien (Services & Bénéfices)

### 1. 🎛️ Un pilotage multi-zones agréable, enfin lisible sur mobile comme sur PC
- **11 interfaces de pilotage instantanées** : du cadran circulaire **Tri-Arc V10** aux vues *Thermostat*, *Bento Grid*, *Faders HomeKit*, *Thumb-Zone* (1 main), *Cartes Empilées*, *Intentions*, *Context HMI*, *Vue Spatiale & Flux*, *Vernier Haptique* ou *Ambient Glass*.
- **Canalisations SX / DX personnalisées** : renommez librement vos bouches soufflantes (*Couloir*, *Chambre*, *Bureau*...) directement depuis la bulle **Interface de Pilotage**, avec synchronisation automatique dans le Cockpit, la Programmation et les Graphiques.
- **Mode Silence ! intelligent temporisé** : besoin de calme pour un film ou une sieste ? D'un geste (1h à 4h), le serveur bascule votre poêle en ralenti silencieux (`7 °C` / ventilation coupée), affiche un compte à rebours temps réel, puis **restaure automatiquement** vos consignes et programmes initiaux à l'échéance.
- **Aide contextuelle intégrée (`?`)** : chaque notion technique (*MAN 41 °C*, *PS Auto*, *P0..P8*, *Comfort Clima*, *DJU*, *Sentinelle 32768*, *K_aero*, *RUL*...) dispose de sa popup explicative en langage clair directement dans l'interface.

### 2. 🪵 Fini les pannes sèches de granulés et les estimations au doigt mouillé
- **Jauge de trémie & gestion du stock de sacs (15 kg)** : suivi continu de la consommation instantanée (`kg/h`), journalière, hebdomadaire et mensuelle — en poids et en euros.
- **Boucle gravimétrique auto-apprenante** : chaque passage sur l'ancre de réserve physique **12 %** (ou confirmation `+1 sac`, `+2 sacs`, `100 %`) affine automatiquement votre facteur combustible `k_intrinsic` via notre assistant `/calibration`.
- **Date de rupture prédite à 7–14 jours** : croisement des prévisions météo locales **Open-Meteo AROME / ECMWF** avec vos habitudes de chauffe, assorti d'un **intervalle de confiance `[P10, P50, P90]`** et d'un bouton pour exclure les journées assurées par un chauffage secondaire.

### 3. 🧠 Copilote énergétique & santé prédictive avant la panne
- **Faut-il chauffer aux granulés ou basculer sur l'appoint aujourd'hui ?** Comparaison économique en direct entre vos granulés et votre chauffage secondaire (**Gaz condensation, Fioul, Électrique Base/HP-HC, EDF Tempo avec alerte Jour Rouge à 18 h, ou Pompe à Chaleur** avec COP dynamique selon la température extérieure et calcul du point de bivalence $T_{\text{biv}}$).
- **Simulateur « Et si… » (100 % lecture seule)** : estimez l'économie annuelle d'une consigne réduite de `-1 °C`, d'une stratégie *Comfort Clima* ou d'un ajustement de ventilation avant même de toucher au poêle.
- **Surveillance mécanique & aéraulique précoce** : détection de dérive du tirage coaxial ($K_{\text{aero}}$ corrigé du vent), encrassement de l'échangeur (rendement de Siegert), alerte **aération / fenêtre ouverte**, précurseurs d'alarmes **`AL02..AL18`** et **carnet légal unifié** (ramonage Décret 2023-641, entretiens PAC/chaudière).

### 4. 🏠 Domotique native 100 % locale (Voix & Automatisations)
- **Pont Thermostat Matter intégré (`UDP 5540`)** : scannez le QR Code depuis **Google Home / Nest Hub**, **Apple Maison** ou **Home Assistant** — contrôle local ultra-rapide sans cloud tiers ni ouverture de port sur votre box.
- **Pont MQTT Home Assistant Auto-Discovery** : publie en lecture seule les capteurs temps réel et les métriques prédictives (`k_intrinsic`, `K_aero`, `RUL`, $\tau_{\text{slow}}$, prévision `P50`).

---

## 🔄 Deux façons d'utiliser Stove Cockpit (et un passage transparent de l'une à l'autre)

| Fonctionnalité | ☁️ Mode Autonome / Repli 4G / Démo | ✨ Conteneur Compagnon « Mode + » (`v2.0.4`) |
| :--- | :---: | :---: |
| **Infrastructure requise** | **Aucune** (navigateur, PWA ou app Capacitor) | Docker sur NAS / Raspberry Pi / Linux (`HTTP :1221`) |
| **Compatibilité 35+ marques Agua IOT + Custom** | ✅ | ✅ |
| **Cockpit 11 interfaces, Chrono P1..P4, Horloge RTC** | ✅ | ✅ |
| **Assistant de démarrage & Popups d'aide (`?`)** | ✅ | ✅ |
| **Passerelle locale UART ESP32 (zéro Cloud)** | — | ✅ |
| **Mode Silence ! temporisé & restauré 24/7** | ⚠️ *Manuel sans minuteur* | ✅ *Automatique serveur* |
| **Métrologie trémie, Calibration & Prévision `[P10..P90]`** | — | ✅ |
| **Supervision 4 volets (3h → 3M) & Export CSV Excel** | — | ✅ |
| **Copilote 2R2C, What-If, Santé $K_{\text{aero}}$/RUL & Carnet légal** | — | ✅ |
| **Pont Matter (`UDP 5540`) + MQTT + Push (`ntfy`/Discord)** | — | ✅ |
| **Synchronisation QR Code chiffrée & Repli 4G/5G** | ✅ *(Client)* | ✅ *(Hôte LAN)* |

> **Zéro donnée arbitraire imposée au premier démarrage :** un conteneur fraîchement installé démarre avec des programmes Chrono et paramètres utilisateur vierges, et ouvre automatiquement l'**Assistant d'initialisation** pour configurer votre installation ou lancer le **Mode Démo 2R2C** en un clic.

---

## 🚀 Installation & Prise en main rapide

### Option A — Déployer le Conteneur Compagnon « Mode + » via Docker Compose (Port `1221`)

Le serveur fonctionne en **HTTP pur sur votre réseau local** (sans certificat SSL complexe à gérer). Pour un accès externe sécurisé, placez-le derrière votre reverse proxy HTTPS (Nginx Proxy Manager, Traefik, Reverse Proxy Synology) ou un VPN (Tailscale / WireGuard).

Créez un fichier **`docker-compose.yml`** (déjà fourni à la racine du dépôt) :

```yaml
services:
  stove-cockpit-server:
    image: ghcr.io/malexxx/stove-cockpit-server:latest
    # Miroir Docker Hub : malexxx/stove-cockpit-server:latest (ou :next pour les pré-versions)
    container_name: stove-cockpit
    restart: unless-stopped
    ports:
      - "1221:8080"       # Interface Web & API HTTP (port hôte fixe 1221 -> conteneur 8080)
      - "5540:5540/udp"   # Pont Thermostat Matter local (UDP)
      - "5540:5540/tcp"   # Pont Thermostat Matter local (TCP)
    volumes:
      # Persistance obligatoire (SQLite, .secret.key, MAJ internes, sauvegardes ZIP, Matter)
      - stove_data:/app/data
    environment:
      - TZ=Europe/Paris
      - OPENBLAS_NUM_THREADS=1
      - OMP_NUM_THREADS=1
      - MKL_NUM_THREADS=1
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3)"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 15s

volumes:
  stove_data:
    name: stove_cockpit_data
```

Lancez ensuite le conteneur en arrière-plan :

```bash
docker compose up -d
```

Ou en une seule commande `docker run` (`linux/amd64` & `linux/arm64`) :

```bash
docker run -d \
  --name stove-cockpit \
  --restart unless-stopped \
  -p 1221:8080 \
  -p 5540:5540/udp \
  -p 5540:5540/tcp \
  -e TZ=Europe/Paris \
  -e OPENBLAS_NUM_THREADS=1 \
  -v stove_cockpit_data:/app/data \
  ghcr.io/malexxx/stove-cockpit-server:latest
```

Ouvrez ensuite **`http://<IP-DE-VOTRE-SERVEUR>:1221/`** :
1. L'**Assistant de première connexion** s'ouvre automatiquement.
2. Choisissez **⚙️ Configurer mon Conteneur** (liaison Cloud Agua IOT ou ESP32, capacité trémie, stock, ville météo) **OU** cliquez directement sur **🧪 Lancer le Mode Démo** pour explorer 30 jours d'historique thermique simulé.
3. En option, ouvrez **Paramètres → Appairage Application Mobile** pour associer votre smartphone par QR Code chiffré **AES-256-GCM** (synchronisation bidirectionnelle avec **priorité automatique au conteneur** en cas de conflit).

---

### 📦 Tutoriel complet — Installation sur NAS Synology (DSM 7.2+ / Container Manager)

Suivez ce guide pas à pas pour installer Stove Cockpit de manière **durable** sur votre NAS Synology (sans jamais perdre vos données ni changer de port au redémarrage).

#### Étape 1 — Créer le dossier persistant dans File Station
1. Ouvrez **File Station** sur DSM.
2. Ouvrez le dossier partagé **`docker`** (créé automatiquement par le paquet *Container Manager*).
3. Créez un nouveau sous-dossier nommé **`stove-cockpit`** (chemin complet : `/volume1/docker/stove-cockpit`).
   > *Astuce : le conteneur ajuste automatiquement ses permissions (`UID 10001`) sur `/app/data` au démarrage — aucune commande SSH ni `chmod` manuel n'est nécessaire.*

#### Méthode A (Recommandée) — Installation en 1 minute via « Projet » (Docker Compose)
1. Ouvrez **Container Manager** sur DSM → onglet **Projet** → cliquez sur **Créer**.
2. Renseignez :
   - **Nom du projet** : `stove-cockpit`
   - **Chemin** : sélectionnez `/docker/stove-cockpit`
   - **Source** : choisissez **Créer un fichier docker-compose.yml**
3. Collez la configuration prête à l'emploi suivante :
   ```yaml
   services:
     stove-cockpit-server:
       image: malexxx/stove-cockpit-server:latest
       # Remplacez :latest par :next si vous souhaitez suivre les pré-versions
       container_name: stove-cockpit
       restart: unless-stopped
       ports:
         - "1221:8080"
         - "5540:5540/udp"
         - "5540:5540/tcp"
       volumes:
         - /volume1/docker/stove-cockpit:/app/data
       environment:
         - TZ=Europe/Paris
         - OPENBLAS_NUM_THREADS=1
         - OMP_NUM_THREADS=1
         - MKL_NUM_THREADS=1
       healthcheck:
         test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3)"]
         interval: 30s
         timeout: 5s
         retries: 3
         start_period: 15s
   ```
   *(Ajustez `/volume1/...` si votre dossier partagé `docker` réside sur `/volume2`.)*
4. Cliquez sur **Suivant** (passez le portail web sauf besoin spécifique), puis **Terminé**.
5. Ouvrez **`http://<IP-DE-VOTRE-SYNOLOGY>:1221/`** dans votre navigateur !

#### Méthode B — Installation manuelle via « Registre / Conteneur » (les 3 pièges à éviter)
Si vous préférez l'assistant visuel classique au lieu d'un Projet :
1. **Registre** : recherchez **`malexxx/stove-cockpit-server`** (ou ajoutez `ghcr.io/malexxx/stove-cockpit-server`) et téléchargez le tag **`latest`** (ou **`next`**).
2. **Conteneur → Créer** → **Paramètres généraux** :
   - ⚠️ **Cochez impérativement « Activer le redémarrage automatique »** (indispensable pour garantir une reprise après coupure NAS).
3. **Paramètres de ports** :
   - ⚠️ **Ne laissez JAMAIS le port local sur `Automatique`** (sinon Docker attribue un port aléatoire type `32791` qui change à chaque redémarrage du conteneur !).
   - Saisissez manuellement les 3 redirections fixes :
     - Port local **`1221`** → Port du conteneur **`8080`** (`TCP`)
     - Port local **`5540`** → Port du conteneur **`5540`** (`UDP`)
     - Port local **`5540`** → Port du conteneur **`5540`** (`TCP`)
4. **Paramètres de volume** → **Ajouter un dossier** :
   - Dossier NAS : `/docker/stove-cockpit` → Chemin d'accès : **`/app/data`** (**Lecture/Écriture**).
5. Démarrez le conteneur et ouvrez **`http://<IP-DE-VOTRE-SYNOLOGY>:1221/`**.

#### Réglages Synology utiles (Pare-feu, Matter mDNS & HTTPS externe)
- **Pare-feu DSM activé ?** (*Panneau de configuration → Sécurité → Pare-feu → Modifier les règles*) : autorisez les ports **`TCP 1221`** et **`UDP/TCP 5540`** pour votre réseau local (`192.168.0.0 / 255.255.0.0`).
- **Pont Matter non détecté en mode `bridge` ?** Les annonces mDNS de Google Home / Apple Maison nécessitent parfois le réseau **`host`** sur Synology. Dans ce cas, passez le mode réseau à `host` et ajoutez `--port 1221` à la commande d'exécution (`python server.py --host 0.0.0.0 --port 1221 ...`) — ou connectez-vous sur `:8080`.
- **Accès HTTPS externe sans exposer le conteneur en direct** : *Panneau de configuration → Portail de connexion → Avancé → Proxy inversé* → créez une règle `https://poele.votre-domaine.fr:443` → `http://127.0.0.1:1221` (pensez aussi à ajouter les en-têtes WebSocket pour le flux temps réel SSE).
- **Mises à jour internes sans recréer le conteneur** : depuis **Paramètres → État Système & Maintenance**, choisissez librement votre canal (**`main`** ou **`next`**) et mettez à jour en 1 clic sans perdre `/app/data`.

---

### Option B — Applications Mobiles (`.apk`, `.aab`, `.ipa`) & PWA

> [!IMPORTANT]
> **Disponibilité des paquets mobiles :** les binaires compilés **Android (`.apk`, `.aab`)** et **iOS (`.ipa`)** ne sont **pas stockés dans le dépôt Git** (fichiers binaires exclus via `.gitignore`).

Vous disposez de **4 moyens simples** pour installer et mettre à jour l'application sur smartphone :

1. **Bouton intégré « 📲 Vérifier / Télécharger l'APK Android »** : disponible directement dans **Paramètres** (et dans **Appairage Application Mobile**) pour détecter la dernière version sur GitHub Releases et télécharger l'`.apk` en un clic (avec conteneur ou en mode autonome).
2. **Installation instantanée en PWA (sans store, Android & iPhone)** : ouvrez `http://<IP-SERVEUR>:1221/` depuis Chrome (Android) ou Safari (iOS) → *« Ajouter à l'écran d'accueil »* (mise à jour automatique sur iOS & Android).
3. **Téléchargement manuel via GitHub Releases / GitHub Actions** :
   - Les workflows CI ([android-release.yml](.github/workflows/android-release.yml) et [ios-release.yml](.github/workflows/ios-release.yml)) compilent automatiquement les paquets **`.apk`**, **`.aab`** et **`.ipa` (non signé / sideloading)** et les joignent aux [**GitHub Releases**](https://github.com/malexxx/Stove-Cockpit/releases) ainsi qu'aux artefacts **Actions** à chaque mise à jour du frontend.
4. **Compilation locale depuis les sources Capacitor** :
   ```bash
   cd frontend
   npm ci && npm run build
   npx cap sync
   # Android (.apk / .aab) via Android Studio ou Gradle :
   cd android && ./gradlew assembleDebug bundleDebug
   # iOS (.ipa) sur macOS via Xcode :
   npx cap open ios
   ```

---

## 🏭 Marques Compatibles (35+ constructeurs Micronova / Agua IOT)

**Nobis-Fi**, **MCZ** (*Easy Connect / Plus / Poêle*), **TurboFonte**, **MyPiazzetta**, **MySuperior**, **EvaCalòr / PuntoFuoco**, **Jolly Mec**, **Klover**, **Ravelli Wi-Fi**, **Bronpi**, **Extraflame** (*Total Control 3.0*), **LAMINOX**, **Lorflam**, **Moretti Design**, **Nordic Fire 2.0**, **Alfaplam**, **Boreal**, **Darwin Evolution (Cola)**, **Elcofire**, **Elfire**, **EOSS**, **Fontana Forni**, **Fonte Flamme**, **Globe-fire**, **GO HEAT**, **Karmek**, **My Corisit**, **Nina**, **Stufe a pellet Italia**, **Thermoflux**, **TS Smart**, **Wi-Phire**, **APP-O BIOEN (Unical)**, ainsi que **tout serveur Agua IOT personnalisé** (URL API + Customer Code configurables).

---

## 🛠️ Architecture Technique & Modèles Scientifiques (`v2.0.4`)

### Vue d'ensemble du système hybride

```mermaid
flowchart LR
    subgraph Clients["Clients (Web PWA · Android/iOS Capacitor · Voix)"]
        UI["Frontend SPA + 11 Cockpits<br/>+ Onboarding & Help Popups"]
        WD["weather_direct.js<br/>(Hors conteneur uniquement)"]
        VOICE["Google Home / Apple Home<br/>Home Assistant"]
    end

    subgraph Container["Conteneur Compagnon Mode + (FastAPI HTTP :8080 · UID 10001)"]
        API["API REST + Flux SSE<br/>Anti-SSRF · Pydantic v2"]
        ENG["Moteurs Physiques 100 % Lecture Seule<br/>2R2C · IMQ · Huber-Ridge WCP/ACI<br/>K_aero · Siegert · EWMA/CUSUM · RUL"]
        SQL["SQLite Multi-Bases WAL<br/>sys + simulation / agua_cloud / local_gateway"]
        MAT["Pont Matter Local<br/>Node.js UDP 5540"]
        MQTT["Pont MQTT Auto-Discovery<br/>Read-Only Analytics"]
    end

    subgraph Stove["Poêle & Environnement"]
        AGUA["Cloud Agua IOT<br/>(35+ Marques)"]
        ESP["Passerelle UART ESP32<br/>(Bus Série Micronova)"]
        OM["Open-Meteo<br/>AROME + ECMWF IFS"]
    end

    UI -->|"Mode + LAN"| API
    UI -.->|"Mode Autonome / Repli 4G"| AGUA
    UI -.->|"Hors Conteneur"| WD
    WD -.-> OM
    API --> ENG --> SQL
    API <--> AGUA
    API <--> ESP
    API --> OM
    API --> MAT <--> VOICE
    ENG --> MQTT --> VOICE
```

### Briques algorithmiques & métrologiques embarquées

1. **Décodage dynamique Micronova & Garde 32768 (`telemetry/dynamic_engine.py`, `decoder.py`)**
   - Résolution canonique des registres `/deviceGetRegistersMap` (`SET` / `GET` / `ENABLE`, masques binaires, formules dynamiques) et détection automatique des capacités (Air simple, Air canalisé `SX` / `DX`, Hydro, Comfort Clima scriptable).
   - Interception systématique de la sentinelle matérielle **`32768` (`0x8000`)** par masque bit-à-bit (`sensor_glitch_mask`) avant tout calcul statistique.
2. **Métrologie gravimétrique IMQ (`src/calibration/nobis_calibration.py`)**
   - Intégration du débit granulés par palier `P0..P8` pondéré par le facteur combustible appris **`k_intrinsic`** et recalé sur l'ancre physique **12 %** (*réserve granulés*) + confirmations utilisateur (`?`).
3. **Jumeau thermique 2R2C & Zone (`analytics/thermal_model.py`, `telemetry/digital_twin.py`)**
   - Identification par moindres carrés récursifs (RLS) à facteur d'oubli sur les phases de chauffe/refroidissement : constante de temps lente $\tau_{\text{slow}}$ (h), coefficient global de déperditions $H_{\text{eff}}$ (W/K), couplage inter-zones (Salon / `SX` / `DX`), apports solaires façade (`global_tilted_irradiance`) et détection de chute brutale (aération / fenêtre ouverte `-2 °C`).
4. **Prévision de consommation & rupture de stock (`analytics/forecast.py`)**
   - Régression robuste **Huber-Ridge** bayésienne sur DJU COSTIC (base `19 °C`) et historique journalier (`daily_energy_summary`), couplée à une **Conformal Prediction** (**Split-WCP & ACI**) fournissant des bornes calibrées **`[P10, P50, P90]`**.
5. **Supervision prédictive & Aéraulique coaxiale (`analytics/stability.py`, `predictive_health.py`)**
   - Filtrage stationnaire exclusivement en régime établi (`TRAVAIL`, sans changement de consigne), masquage des épisodes venteux (`> 40 / 55 km/h`) et **compensation quadratique du vent** sur $K_{\text{aero}} - \hat{c}_w v^2$.
   - Calcul des pertes sensibles de **Siegert**, suivi de ligne de base Phase I (auto-réinitialisée sur `maintenance_events.resets_baseline = 1`), cartes de contrôle **EWMA + CUSUM** avec hystérésis 2 jours, estimation **Theil-Sen** du **RUL** (*Remaining Useful Life* en jours) et matrice précoce sur **6 familles de pannes (`AL02` à `AL18`)**.
   - Escalade intelligente des alertes (`process_stateful_alert`, cooldowns `24h → 72h → 7j`) et acquittement utilisateur.
6. **Sécurité & durcissement de production**
   - Secrets SQLite chiffrés par **Fernet** (`AES-128-CBC + HMAC`, clé `0600`) ; transfert d'appairage QR chiffré de bout en bout en **AES-256-GCM**.
   - Filtrage **anti-SSRF** strict sur Webhooks, Passerelle UART locale, URLs Cloud Agua personnalisées et Broker MQTT ; protection anti-injection `pip` (`CWE-88`), anti-CSV formula injection (`CWE-1236`), validation stricte **Pydantic v2** (`extra="ignore"`, bornage explicite), conteneur rootless (`UID 10001` via `setpriv` + `tini`), image nettoyée de `setuptools < 84.1.0` (y compris roues `ensurepip/_bundled`) et **SBOM / Provenance OCI**.
   - Politique de rétention SQLite 3 étages avec `auto_vacuum = INCREMENTAL` (`30 j` trames brutes, `730 j` télémétrie typée, `5 ans` agrégats 15 min, carnet légal illimité).

---

## 🧪 Développement, Linting & Tests

### Frontend (`frontend/`)
```bash
cd frontend
npm ci
npm test          # Vitest (providers, sécurité AES-GCM, formule Micronova, météo)
npm run build     # Compilation SPA + Tailwind CSS v4
```

### Backend & Contrôles globaux (`backend/`)
```bash
python -m ruff check backend scripts
python scripts/sync_version.py --check
node --check backend/matter_bridge/bridge.mjs

cd backend
pip install -r requirements-dev.txt
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 pytest -q --ignore=tests/test_ui_playwright.py tests
```

---

## ⚖️ Avertissement & Licence

- **Avertissement** : projet communautaire indépendant, **non affilié à Nobis S.r.l., Micronova S.r.l. ou tout autre constructeur cité**. Les marques restent la propriété de leurs détenteurs respectifs.
- **Licence** : [MIT](LICENSE).
