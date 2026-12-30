const manifest = { name: "VDS Control" };
const API_VERSION = 2;
const internalAPIConnection =
  window.__DECKY_SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED_deckyLoaderAPIInit;

if (!internalAPIConnection) {
  throw new Error("[@decky/api]: Failed to connect to Decky Loader.");
}

let api;
try {
  api = internalAPIConnection.connect(API_VERSION, manifest.name);
} catch {
  api = internalAPIConnection.connect(1, manifest.name);
}

const callable = api.callable;
const routerHook = api.routerHook;
const toaster = api.toaster;

const React = window.SP_REACT;
const h = React.createElement;
const DFL = window.DFL;

const getStateApi = callable("get_state");
const getFastStateApi = callable("get_fast_state");
const getSettingsApi = callable("get_settings");
const setSettingsApi = callable("set_settings");
const setAudioVolumesApi = callable("set_audio_volumes");
const setKytySpeakerVolApi = callable("set_kyty_speaker_vol");
const playSpeakerChimeApi = callable("play_speaker_chime");
const updateControllerVdsApi = callable("update_controller_vds");
const buzzControllerApi = callable("buzz_controller");
const testLightbarApi = callable("test_lightbar");
const setLightbarRawApi = callable("set_lightbar_raw");
const setKytyLightBrightnessApi = callable("set_kyty_light_brightness");
const flashLowBatteryLedApi = callable("flash_low_battery_led");
const testAdaptiveTriggersApi = callable("test_adaptive_triggers");
const setMicEnabledApi = callable("set_mic_enabled");
const setMicVolumeApi = callable("set_mic_volume");
const applyHwAudioGainsApi = callable("apply_hw_audio_gains");
const setHeadphoneDefaultApi = callable("set_headphone_default");
const attachControllerApi = callable("attach_controller");
const installOrStartVdsApi = callable("install_or_start_vds");
const checkPluginUpdateApi = callable("check_plugin_update");
const installPluginUpdateApi = callable("install_plugin_update");

const store = {
  vds_installed: true,
  vds_running: true,
  controllers: [],
  unregistered: [],
  audio: null,
  kyty: null,
  update: null,
  notifiedUpdateVer: "",
  lastKytyMtime: 0,
  settings: {
    show_in_header: true,
    show_percentage: true,
    low_battery_notify: true,
    new_controller_notify: true,
    low_battery_led_flash: true,
    color_theme: "traffic",
    yellow_threshold: 50,
    red_threshold: 20,
    header_position: "before_bell",
    lightbar_color: "cyan",
    lightbar_brightness: 100,
    lightbar_rgb: "0 210 185",
    auto_switch_headphone: true,
    sync_kyty_speaker: true,
    sync_kyty_lightbar: true,
    speaker_boost: false,
    speaker_pre_gain: 2,
    headphone_boost: false,
    headphone_hw_gain: 102,
    mic_boost: false,
    mic_hw_gain: 32,
    check_plugin_updates: true,
  },
  steamLedSynced: false,
  listeners: new Set(),
  notifiedLow: new Set(),
  notifiedFault: new Set(),
  notifiedNew: new Set(),
  emit() {
    for (const fn of this.listeners) {
      try {
        fn();
      } catch (e) {
        console.error("VDS Control listener error", e);
      }
    }
  },
  subscribe(fn) {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  },
};

function getGamepadWindow() {
  try {
    const mainWin = window.SteamUIStore?.WindowStore?.GamepadUIMainWindowInstance;
    if (mainWin?.BrowserWindow?.document) return mainWin.BrowserWindow;
    const wins = window.SteamUIStore?.WindowStore?.SteamUIWindows;
    if (Array.isArray(wins)) {
      for (const w of wins) {
        if (w?.BrowserWindow?.document) return w.BrowserWindow;
      }
    }
    const popups = window.g_PopupManager?.m_mapPopups;
    if (popups && typeof popups.values === "function") {
      for (const p of popups.values()) {
        if (p?.m_popup?.document && p.m_strName?.includes("SP")) return p.m_popup;
      }
      for (const p of popups.values()) {
        if (p?.m_popup?.document) return p.m_popup;
      }
    }
  } catch (e) {
    console.error("VDS Control getGamepadWindow error", e);
  }
  return window;
}

async function refreshState() {
  try {
    const st = await getStateApi();
    if (st && typeof st === "object") {
      store.vds_installed = st.vds_installed !== false;
      store.vds_running = st.vds_running !== false;
      store.controllers = Array.isArray(st.controllers) ? st.controllers : [];
      store.unregistered = Array.isArray(st.unregistered) ? st.unregistered : [];
      store.audio = st.audio || null;
      store.kyty = st.kyty || null;
      store.update = st.update || null;

      // Notify once per new plugin version when available
      if (
        store.settings.check_plugin_updates !== false &&
        store.update?.available &&
        store.update.latest &&
        store.notifiedUpdateVer !== store.update.latest &&
        toaster &&
        toaster.toast
      ) {
        store.notifiedUpdateVer = store.update.latest;
        try {
          toaster.toast({
            title: `VDS Control v${store.update.latest} disponivel`,
            body: store.update.pacman_managed
              ? "Atualize pelo pacman -Syu ou pelo painel do VDS Control."
              : "Abra o VDS Control no menu (...) para atualizar em 1 clique!",
            duration: 7000,
          });
        } catch {}
      }

      const lowLimit = store.settings.red_threshold || 20;
      if (toaster && toaster.toast) {
        for (const c of store.controllers) {
          const ps = getPowerState(c);
          const isFault = isFaultPowerState(ps);

          if (store.settings.low_battery_notify) {
            if (ps === "discharging" && typeof c.battery === "number" && c.battery > 0 && c.battery <= lowLimit && !store.notifiedLow.has(c.address)) {
              store.notifiedLow.add(c.address);
              try {
                toaster.toast({
                  title: "DualSense — Bateria Fraca",
                  body: `Carga em ${c.battery}%`,
                  duration: 5000,
                });
              } catch {}
            } else if (ps !== "discharging" || (typeof c.battery === "number" && c.battery >= lowLimit + 5)) {
              store.notifiedLow.delete(c.address);
            }
          }

          if (isFault && !store.notifiedFault.has(c.address)) {
            store.notifiedFault.add(c.address);
            try {
              toaster.toast({
                title: "DualSense — Carga Pausada",
                body: `${getPowerStatusLabel(ps)} (protecao ativa; bateria nao esta zerada).`,
                duration: 6000,
              });
            } catch {}
          } else if (!isFault) {
            store.notifiedFault.delete(c.address);
          }
        }
      }

      if (store.settings.new_controller_notify && toaster && toaster.toast) {
        const currentUnreg = new Set(store.unregistered.map((u) => u.address));
        for (const u of store.unregistered) {
          if (!store.notifiedNew.has(u.address)) {
            store.notifiedNew.add(u.address);
            try {
              toaster.toast({
                title: "Novo DualSense Detectado",
                body: "Abra o VDS Control no menu (...) para ativar alto-falante, microfone e HD-haptics!",
                duration: 7000,
              });
            } catch {}
          }
        }
        for (const oldAddr of Array.from(store.notifiedNew)) {
          if (!currentUnreg.has(oldAddr)) store.notifiedNew.delete(oldAddr);
        }
      }

      store.emit();
    }
  } catch (e) {
    console.error("VDS Control refreshState error", e);
  }
}

function applyFastState(list) {
  if (!Array.isArray(list)) return;
  if (list.length === 0) {
    if (store.controllers.length > 0) {
      store.controllers = [];
      store.emit();
    }
    return;
  }
  if (list.length !== store.controllers.length) {
    refreshState();
    return;
  }
  const byMac = new Map(store.controllers.map((c) => [c.address, c]));
  let changed = false;
  const next = [];
  for (const item of list) {
    const existing = byMac.get(item.address);
    if (!existing) {
      refreshState();
      return;
    }
    const nextBat = item.battery;
    const nextChg = !!item.charging;
    const nextPs = item.power_state || (nextChg ? "charging" : "discharging");
    const nextDiag = item.hid_diag || "";
    const nextHs = !!item.headset;
    if (
      existing.battery !== nextBat ||
      !!existing.charging !== nextChg ||
      (existing.power_state || "") !== nextPs ||
      (existing.hid_diag || "") !== nextDiag ||
      !!existing.headset !== nextHs
    ) {
      changed = true;
      next.push({
        ...existing,
        battery: nextBat,
        charging: nextChg,
        power_state: nextPs,
        hid_diag: nextDiag,
        headset: nextHs,
      });
    } else {
      next.push(existing);
    }
  }
  if (changed) {
    store.controllers = next;
    store.emit();
  }
}

async function loadSettings() {
  try {
    const s = await getSettingsApi();
    if (s && typeof s === "object") {
      store.settings = { ...store.settings, ...s };
      store.emit();
    }
  } catch (e) {
    console.error("VDS Control loadSettings error", e);
  }
}

async function updateSetting(key, value) {
  const next = { ...store.settings, [key]: value };
  if (key === "yellow_threshold" && next.red_threshold >= value) {
    next.red_threshold = Math.max(5, value - 5);
  }
  if (key === "red_threshold" && next.yellow_threshold <= value) {
    next.yellow_threshold = Math.min(90, value + 5);
  }
  store.settings = next;
  store.emit();
  syncHeaderDom();
  try {
    const s = await setSettingsApi(store.settings);
    if (s && typeof s === "object") {
      store.settings = { ...store.settings, ...s };
      store.emit();
      syncHeaderDom();
    }
  } catch (e) {
    console.error("VDS Control setSettings error", e);
  }
}

const PRESET_RGB = {
  cyan: [0, 210, 185],
  ps5_blue: [0, 60, 255],
  white: [200, 220, 255],
  green: [0, 220, 80],
  purple: [150, 30, 255],
  red: [255, 20, 20],
  off: [0, 0, 0],
};

function rgbToHsv(r, g, b) {
  const rn = r / 255;
  const gn = g / 255;
  const bn = b / 255;
  const max = Math.max(rn, gn, bn);
  const min = Math.min(rn, gn, bn);
  const d = max - min;
  let hVal = 0;
  if (d !== 0) {
    if (max === rn) hVal = ((gn - bn) / d) % 6;
    else if (max === gn) hVal = (bn - rn) / d + 2;
    else hVal = (rn - gn) / d + 4;
    hVal *= 60;
    if (hVal < 0) hVal += 360;
  }
  const sVal = max === 0 ? 0 : d / max;
  return { h: hVal, s: sVal, v: max };
}

function parseRgbStr(str) {
  const parts = String(str || "0 210 185")
    .trim()
    .split(/\s+/)
    .map((n) => Math.max(0, Math.min(255, parseInt(n, 10) || 0)));
  return parts.length === 3 ? parts : [0, 210, 185];
}

function matchPresetByRgb(r, g, b) {
  for (const [key, [pr, pg, pb]] of Object.entries(PRESET_RGB)) {
    if (key === "off") continue;
    if (Math.abs(r - pr) <= 18 && Math.abs(g - pg) <= 18 && Math.abs(b - pb) <= 18) {
      return key;
    }
  }
  return "steam_custom";
}

function getSteamDualSense() {
  try {
    const cs = window.ControllerStore;
    if (!cs) return null;
    let list = [];
    if (typeof cs.GetControllers === "function") {
      list = cs.GetControllers() || [];
    } else if (Array.isArray(cs.m_vecControllers)) {
      list = cs.m_vecControllers;
    } else if (typeof cs.GetController === "function") {
      for (let i = 0; i < 8; i++) {
        const c = cs.GetController(i);
        if (c && c.nControllerIndex !== undefined && c.nControllerIndex < 16) list.push(c);
      }
    }
    const ds = list.find(
      (c) =>
        c &&
        (c.unVendorID === 0x054c ||
          c.eControllerType === 45 ||
          c.eControllerType === 48 ||
          /dualsense|ps5/i.test(String(c.strName || "")))
    );
    return ds || list[0] || null;
  } catch {
    return null;
  }
}

let lastLocalLedWriteTs = 0;
let lastSteamLedSig = "";
let steamLedSaveTimer = null;

function syncFromSteamController() {
  if (Date.now() - lastLocalLedWriteTs < 2000) return;
  const sc = getSteamDualSense();
  if (!sc || typeof sc.flLEDBrightness !== "number") return;

  const steamPct = Math.max(0, Math.min(100, Math.round(sc.flLEDBrightness * 100)));
  const r = Math.max(0, Math.min(255, Math.round(sc.nLEDColorR ?? 0)));
  const g = Math.max(0, Math.min(255, Math.round(sc.nLEDColorG ?? 210)));
  const b = Math.max(0, Math.min(255, Math.round(sc.nLEDColorB ?? 185)));
  const hasRgb = r > 0 || g > 0 || b > 0;
  const rgbStr = hasRgb ? `${r} ${g} ${b}` : store.settings.lightbar_rgb || "0 210 185";
  const sig = `${steamPct}|${rgbStr}`;

  if (!store.steamLedSynced) {
    store.steamLedSynced = true;
  }
  if (sig === lastSteamLedSig) return;
  lastSteamLedSig = sig;

  const nextPreset =
    steamPct === 0
      ? "off"
      : hasRgb
      ? matchPresetByRgb(r, g, b)
      : store.settings.lightbar_color || "cyan";

  const changed =
    store.settings.lightbar_brightness !== steamPct ||
    store.settings.lightbar_rgb !== rgbStr ||
    store.settings.lightbar_color !== nextPreset;

  if (changed) {
    store.settings = {
      ...store.settings,
      lightbar_brightness: steamPct,
      lightbar_rgb: rgbStr,
      lightbar_color: nextPreset,
    };
    store.emit();
    setSettingsApi(store.settings).catch(() => {});
    if (steamPct > 0 && store.kyty?.installed && store.settings.sync_kyty_lightbar !== false) {
      setKytyLightBrightnessApi(Math.max(10, steamPct)).catch(() => {});
    }
  }
}

function applyLightbarSynced(preset, brightnessPct) {
  lastLocalLedWriteTs = Date.now();
  const isOff = preset === "off";
  const pct = isOff ? 0 : Math.max(0, Math.min(100, Math.round(brightnessPct)));
  const rgbArr =
    preset === "steam_custom"
      ? parseRgbStr(store.settings.lightbar_rgb)
      : PRESET_RGB[preset] || PRESET_RGB.cyan;
  const rgbStr = `${rgbArr[0]} ${rgbArr[1]} ${rgbArr[2]}`;

  const syncKytyLight = !!(
    store.kyty?.installed &&
    store.settings.sync_kyty_lightbar !== false &&
    !isOff &&
    pct > 0
  );

  store.settings = {
    ...store.settings,
    lightbar_color: preset,
    lightbar_brightness: pct,
    lightbar_rgb: isOff ? store.settings.lightbar_rgb || "0 210 185" : rgbStr,
  };
  if (syncKytyLight && store.kyty) {
    store.kyty = { ...store.kyty, light_brightness: Math.max(10, Math.min(100, pct)) };
  }
  lastSteamLedSig = `${pct}|${store.settings.lightbar_rgb}`;
  store.emit();

  // 1. Live update in Steam (Preview immediately, Save debounced)
  const sc = getSteamDualSense();
  const inp = window.SteamClient?.Input;
  if (sc && inp) {
    const idx = sc.nControllerIndex ?? 0;
    const hsv = rgbToHsv(rgbArr[0], rgbArr[1], rgbArr[2]);
    const flBright = pct / 100;
    try {
      if (typeof inp.InitializeControllerPersonalizationSettings === "function") {
        inp.InitializeControllerPersonalizationSettings(idx);
      }
      if (typeof inp.PreviewControllerLEDColor === "function") {
        inp.PreviewControllerLEDColor(hsv.h, hsv.s, flBright);
      }
    } catch (e) {
      console.error("VDS Control Steam LED preview error", e);
    }
  }

  if (steamLedSaveTimer) clearTimeout(steamLedSaveTimer);
  steamLedSaveTimer = setTimeout(async () => {
    lastLocalLedWriteTs = Date.now();
    try {
      const scNow = getSteamDualSense();
      const inpNow = window.SteamClient?.Input;
      if (scNow && inpNow && typeof inpNow.SaveControllerPersonalizationSettings === "function") {
        inpNow.SaveControllerPersonalizationSettings(scNow.nControllerIndex ?? 0);
      }
    } catch (e) {
      console.error("VDS Control Steam LED save error", e);
    }
    try {
      await setSettingsApi(store.settings);
      const ledRes = await setLightbarRawApi(isOff ? "0 0 0" : rgbStr, pct, syncKytyLight);
      if (ledRes?.kyty?.mtime) {
        store.lastKytyMtime = ledRes.kyty.mtime;
      }
    } catch (e) {
      console.error("VDS Control backend LED save error", e);
    }
  }, 180);
}

let audioDebounceTimer = null;
function mapSpeakerToKyty(speakerVol) {
  return speakerVol <= 100 ? 100 : Math.min(200, 100 + (speakerVol - 100) * 2);
}

function updateAudioVolumes(speakerVol, hapticsVol, playChime) {
  const maxSp = store.settings.speaker_boost ? 150 : 100;
  const sp = Math.max(0, Math.min(maxSp, Math.round(speakerVol)));
  const hp = Math.max(0, Math.min(100, Math.round(hapticsVol)));
  const syncKyty = !!(store.kyty?.installed && store.settings.sync_kyty_speaker !== false);
  if (store.audio) {
    store.audio = { ...store.audio, speaker_vol: sp, haptics_vol: hp };
  }
  if (syncKyty && store.kyty) {
    store.kyty = { ...store.kyty, speaker_vol: mapSpeakerToKyty(sp) };
  }
  store.emit();
  if (audioDebounceTimer) clearTimeout(audioDebounceTimer);
  audioDebounceTimer = setTimeout(async () => {
    try {
      const res = await setAudioVolumesApi(sp, hp, !!playChime, syncKyty);
      if (res?.kyty?.mtime) {
        store.lastKytyMtime = res.kyty.mtime;
      }
    } catch (e) {
      console.error("VDS Control setAudioVolumes error", e);
    }
  }, 180);
}

let micVolDebounceTimer = null;
function updateMicVolume(vol) {
  const maxMv = store.settings.mic_boost ? 150 : 100;
  const mv = Math.max(0, Math.min(maxMv, Math.round(vol)));
  if (store.audio) {
    store.audio = { ...store.audio, mic_vol: mv };
    store.emit();
  }
  if (micVolDebounceTimer) clearTimeout(micVolDebounceTimer);
  micVolDebounceTimer = setTimeout(async () => {
    try {
      await setMicVolumeApi(mv);
    } catch (e) {
      console.error("VDS Control setMicVolume error", e);
    }
  }, 180);
}

let hwGainDebounceTimer = null;
function applyHwAudioGains(patch, playChime = false) {
  const next = { ...store.settings, ...patch };
  if (!next.speaker_boost) next.speaker_pre_gain = Math.min(2, next.speaker_pre_gain ?? 2);
  if (!next.headphone_boost) next.headphone_hw_gain = Math.min(102, next.headphone_hw_gain ?? 102);
  if (!next.mic_boost) next.mic_hw_gain = Math.min(32, next.mic_hw_gain ?? 32);
  store.settings = next;
  store.emit();
  if (hwGainDebounceTimer) clearTimeout(hwGainDebounceTimer);
  hwGainDebounceTimer = setTimeout(async () => {
    try {
      const saved = await setSettingsApi(store.settings);
      if (saved && typeof saved === "object") {
        store.settings = { ...store.settings, ...saved };
        store.emit();
      }
      await applyHwAudioGainsApi(
        store.settings.speaker_pre_gain,
        store.settings.headphone_hw_gain,
        store.settings.mic_hw_gain,
        !!playChime
      );
    } catch (e) {
      console.error("VDS Control applyHwAudioGains error", e);
    }
  }, 180);
}

let kytyVolDebounceTimer = null;
function updateKytySpeakerVol(vol) {
  if (store.kyty) {
    store.kyty = { ...store.kyty, speaker_vol: vol };
    store.emit();
  }
  if (kytyVolDebounceTimer) clearTimeout(kytyVolDebounceTimer);
  kytyVolDebounceTimer = setTimeout(async () => {
    try {
      const res = await setKytySpeakerVolApi(vol);
      if (res?.mtime) {
        store.lastKytyMtime = res.mtime;
      }
    } catch (e) {
      console.error("VDS Control setKytySpeakerVol error", e);
    }
  }, 180);
}

let vdsDebounceTimer = null;
function updateControllerVds(ctrl, patch) {
  const updated = { ...ctrl, ...patch };
  store.controllers = store.controllers.map((c) => (c.address === ctrl.address ? updated : c));
  store.emit();
  if (vdsDebounceTimer) clearTimeout(vdsDebounceTimer);
  vdsDebounceTimer = setTimeout(async () => {
    try {
      await updateControllerVdsApi(
        updated.address,
        updated.haptics_strength,
        updated.rumble_strength,
        updated.audio_buffer,
        updated.pad_click
      );
    } catch (e) {
      console.error("VDS Control updateControllerVds error", e);
    }
  }, 220);
}

const FAULT_POWER_STATES = new Set([
  "temp_error",
  "voltage_or_temp_fault",
  "charging_error",
  "charge_paused",
]);

function getPowerState(c) {
  if (c && c.power_state) return c.power_state;
  return c && c.charging ? "charging" : "discharging";
}

function isFaultPowerState(ps) {
  return FAULT_POWER_STATES.has(ps);
}

function getPowerStatusLabel(ps) {
  switch (ps) {
    case "discharging":
      return "Na bateria";
    case "charging":
      return "Carregando";
    case "full":
      return "Bateria cheia";
    case "temp_error":
      return "Carga pausada (temperatura)";
    case "voltage_or_temp_fault":
      return "Carga pausada (tensao/temp)";
    case "charging_error":
      return "Erro de carregamento";
    case "charge_paused":
      return "Carga pausada";
    default:
      return "Status desconhecido";
  }
}

function getBatteryColor(bat, charging, settings, powerState) {
  const s = settings || store.settings;
  if (isFaultPowerState(powerState)) return "#f0b429";
  if (charging || powerState === "charging" || powerState === "full") return "#59bf40";
  if (typeof bat !== "number") return "rgba(255,255,255,0.75)";
  const redAt = Number(s.red_threshold ?? 20);
  const yellowAt = Number(s.yellow_threshold ?? 50);

  if (s.color_theme === "steam") {
    if (bat <= redAt) return "#e04f4f";
    return "rgba(255,255,255,0.92)";
  }
  if (bat <= redAt) return "#e04f4f";
  if (bat <= yellowAt) return "#f0b429";
  return "#59bf40";
}

function buildHeaderInnerHTML(controllers, settings) {
  if (!settings.show_in_header || !controllers.length) return "";
  return controllers
    .map((c) => {
      const ps = getPowerState(c);
      const isFault = isFaultPowerState(ps);
      const isCharging = c.charging || ps === "charging" || ps === "full";
      const bat = typeof c.battery === "number" ? Math.max(0, Math.min(100, c.battery)) : null;
      const color = getBatteryColor(bat, isCharging, settings, ps);
      const textColor = isFault ? "#f0b429" : "rgba(255,255,255,0.92)";
      const fillW = isFault || bat === null ? 0 : Math.round((bat / 100) * 14);
      const headsetSvg = c.headset
        ? `<svg width="16" height="14" viewBox="0 0 24 21" fill="none" style="display:block;opacity:0.92;flex-shrink:0;margin-right:4px">
        <path d="M4 13.5V11C4 6.58 7.58 3 12 3C16.42 3 20 6.58 20 11V13.5" stroke="currentColor" stroke-width="2.1" stroke-linecap="round"/>
        <rect x="2.5" y="12" width="4.2" height="7" rx="2" fill="currentColor"/>
        <rect x="17.3" y="12" width="4.2" height="7" rx="2" fill="currentColor"/>
      </svg>`
        : "";
      const padSvg = `<svg width="22" height="14" viewBox="1.5 7.2 21 12.8" fill="none" style="display:block;opacity:0.92;flex-shrink:0">
        <path d="M6.5 8.5C4.5 8.5 3.3 10.2 2.7 13.4C2.1 16.5 2.7 18.5 4.3 18.8C5.4 19 6.3 18 7.3 16.6C7.9 15.8 8.6 15.5 9.6 15.5H14.4C15.4 15.5 16.1 15.8 16.7 16.6C17.7 18 18.6 19 19.7 18.8C21.3 18.5 21.9 16.5 21.3 13.4C20.7 10.2 19.5 8.5 17.5 8.5H6.5Z" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/>
        <circle cx="8" cy="12" r="1.1" fill="currentColor"/>
        <circle cx="16" cy="12" r="1.1" fill="currentColor"/>
      </svg>`;
      const innerIcon = isFault
        ? `<rect x="9.3" y="3.2" width="1.6" height="4.8" rx="0.8" fill="#f0b429"/><circle cx="10.1" cy="9.9" r="0.95" fill="#f0b429"/>`
        : isCharging
        ? `<path d="M11.5 2.5L7.5 7.5H10.5L9.5 11.5L13.5 6.5H10.5L11.5 2.5Z" fill="#0e141b"/>`
        : "";
      const batSvg = `<svg width="22" height="14" viewBox="0 0 22 14" fill="none" style="display:block;flex-shrink:0">
        <rect x="1" y="2" width="18" height="10" rx="2" stroke="${isFault ? "#f0b429" : "currentColor"}" stroke-width="1.5" opacity="0.90"/>
        <rect x="19.5" y="4.8" width="2" height="4.4" rx="0.8" fill="${isFault ? "#f0b429" : "currentColor"}" opacity="0.90"/>
        <rect x="3" y="4" width="${fillW}" height="6" rx="1" fill="${color}"/>
        ${innerIcon}
      </svg>`;
      const pctText = !settings.show_percentage
        ? ""
        : isFault
        ? `<span style="font-size:11px;font-weight:600;line-height:1;color:${textColor}">Pausa</span>`
        : bat !== null
        ? `<span style="font-size:13px;font-weight:500;line-height:1;color:${textColor};font-variant-numeric:tabular-nums">${bat}%</span>`
        : "";
      return `<span style="display:inline-flex;align-items:center;gap:4px;color:rgba(255,255,255,0.90)">${headsetSvg}${padSvg}${batSvg}${pctText}</span>`;
    })
    .join(`<span style="width:8px;display:inline-block"></span>`);
}

function findClockAnchor(spWin) {
  const doc = spWin?.document;
  if (!doc || !doc.body) return null;
  const walker = doc.createTreeWalker(doc.body, NodeFilter.SHOW_ELEMENT);
  let node;
  while ((node = walker.nextNode())) {
    if (node.id === SLOT_ID) continue;
    if (node.childElementCount === 0) {
      const txt = (node.textContent || "").trim();
      if (/^\d{1,2}:\d{2}(\s?[AP]M)?$/i.test(txt)) {
        const rect = node.getBoundingClientRect();
        if (rect.width > 15 && rect.height > 8 && rect.top >= 0 && rect.top < 60 && rect.left > spWin.innerWidth * 0.5) {
          let child = node;
          let parent = node.parentElement;
          while (parent && parent !== doc.body) {
            const cs = spWin.getComputedStyle(parent);
            const pRect = parent.getBoundingClientRect();
            if (cs.display.includes("flex") && parent.children.length >= 3 && pRect.height <= 80) {
              return { container: parent, before: child };
            }
            child = parent;
            parent = parent.parentElement;
          }
          if (node.parentElement) {
            return { container: node.parentElement, before: node };
          }
        }
      }
    }
  }
  return null;
}

const SLOT_ID = "vds-control-steam-header-slot";

let lastHeaderPosition = null;

function syncHeaderDom(forceReposition = false) {
  const spWin = getGamepadWindow();
  const doc = spWin?.document;
  if (!doc) return;

  const html = buildHeaderInnerHTML(store.controllers, store.settings);
  let slot = doc.getElementById(SLOT_ID);

  if (!html) {
    if (slot) slot.remove();
    return;
  }

  const pos = store.settings.header_position || "before_bell";
  const minRightX = spWin.innerWidth * 0.45;

  // Fast path: slot already mounted, position unchanged, and still safely on the right half
  if (slot && slot.isConnected && !forceReposition && lastHeaderPosition === pos) {
    const sRect = slot.getBoundingClientRect();
    const isOnRight = sRect.width > 0 && sRect.left >= minRightX;
    if (isOnRight) {
      if (slot.innerHTML !== html) {
        slot.innerHTML = html;
      }
      return;
    }
  }

  const anchor = findClockAnchor(spWin);
  if (!anchor || !anchor.container) {
    if (slot) slot.remove();
    return;
  }

  if (!slot) {
    slot = doc.createElement("div");
    slot.id = SLOT_ID;
    slot.style.cssText =
      "display:inline-flex;align-items:center;gap:6px;margin:0 2px 0 12px;padding:0 2px;pointer-events:none;user-select:none;font-family:inherit;flex-shrink:0;text-shadow:0 1px 2px rgba(0,0,0,0.45);";
  }

  const realChildren = Array.from(anchor.container.children).filter((el) => el.id !== SLOT_ID);
  const clockIdx = realChildren.indexOf(anchor.before);

  const safeTargets = [anchor.before];
  for (let i = clockIdx - 1; i >= 0; i--) {
    const el = realChildren[i];
    const r = el.getBoundingClientRect();
    const cs = spWin.getComputedStyle(el);
    if (r.width <= 0 || r.height <= 0) continue;
    if (r.left < minRightX || r.width >= spWin.innerWidth * 0.25) break;
    const ml = parseFloat(cs.marginLeft || "0") || 0;
    if (ml > 60) break;
    safeTargets.push(el);
  }

  let offset = 3;
  if (pos === "before_net") offset = 2;
  else if (pos === "before_clock") offset = 0;

  let targetIdx = Math.min(offset, safeTargets.length - 1);
  let targetBefore = safeTargets[targetIdx];

  if (slot.parentElement !== anchor.container || slot.nextElementSibling !== targetBefore) {
    anchor.container.insertBefore(slot, targetBefore);
  }
  if (slot.innerHTML !== html) {
    slot.innerHTML = html;
  }
  while (targetIdx > 0 && slot.getBoundingClientRect().left < minRightX) {
    targetIdx--;
    targetBefore = safeTargets[targetIdx];
    anchor.container.insertBefore(slot, targetBefore);
  }
  lastHeaderPosition = pos;
}

function VdsBatteryGlobal() {
  React.useEffect(() => {
    syncHeaderDom();
    syncFromSteamController();
    const unsub = store.subscribe(syncHeaderDom);
    const keepAlive = setInterval(() => {
      syncHeaderDom();
      syncFromSteamController();
    }, 2500);
    return () => {
      unsub();
      clearInterval(keepAlive);
      const spWin = getGamepadWindow();
      const slot = spWin?.document?.getElementById(SLOT_ID);
      if (slot) slot.remove();
    };
  }, []);
  return null;
}

function BatteryIconReact({ size = 18 }) {
  return h(
    "svg",
    { width: size, height: size, viewBox: "0 0 24 24", fill: "none" },
    h("rect", {
      x: 2,
      y: 6,
      width: 17,
      height: 12,
      rx: 2.5,
      stroke: "currentColor",
      strokeWidth: 2,
    }),
    h("rect", { x: 20, y: 9.5, width: 2.2, height: 5, rx: 1, fill: "currentColor" }),
    h("rect", { x: 5, y: 9, width: 11, height: 6, rx: 1, fill: "currentColor" })
  );
}

const THEME_OPTIONS = [
  { data: "traffic", label: "Semaforo (Verde / Amarelo / Vermelho)" },
  { data: "steam", label: "Steam Oficial (Branco)" },
];

const POSITION_OPTIONS = [
  { data: "before_bell", label: "Antes do sino (padrao)" },
  { data: "before_net", label: "Antes do icone de rede" },
  { data: "before_clock", label: "Ao lado do relogio" },
];

const BUFFER_OPTIONS = [
  { data: 32, label: "32 (ultra baixa latencia)" },
  { data: 48, label: "48 (baixa latencia)" },
  { data: 64, label: "64 (padrao recomendado)" },
  { data: 96, label: "96 (estavel)" },
  { data: 128, label: "128 (maxima estabilidade)" },
];

const LIGHTBAR_OPTIONS = [
  { data: "cyan", label: "Ciano Steam (padrao)" },
  { data: "ps5_blue", label: "Azul PS5" },
  { data: "white", label: "Branco gelo" },
  { data: "green", label: "Verde" },
  { data: "purple", label: "Roxo" },
  { data: "red", label: "Vermelho" },
  { data: "steam_custom", label: "Personalizada (Steam)" },
  { data: "off", label: "Desligado" },
];

const PAD_CLICK_OPTIONS = [
  { data: "strong", label: "Forte (padrao)" },
  { data: "medium", label: "Medio" },
  { data: "weak", label: "Suave" },
  { data: "off", label: "Desligado" },
];

const SPEAKER_PREGAIN_OPTIONS = [
  { data: 2, label: "+6 dB (Padrao PS5)" },
  { data: 3, label: "+9 dB (+3 dB)" },
  { data: 4, label: "+12 dB (+6 dB)" },
  { data: 5, label: "+15 dB (+9 dB)" },
  { data: 6, label: "+18 dB (+12 dB)" },
  { data: 7, label: "+21 dB (Maximo DSP)" },
];

function Content() {
  const [, forceUpdate] = React.useReducer((x) => x + 1, 0);
  const [loading, setLoading] = React.useState(false);

  React.useEffect(() => {
    const unsub = store.subscribe(forceUpdate);
    syncFromSteamController();
    refreshState();
    return unsub;
  }, []);

  const controllers = store.controllers;
  const unregistered = store.unregistered;
  const audio = store.audio;
  const kyty = store.kyty;
  const update = store.update;
  const settings = store.settings;
  const primaryVds = controllers.find((c) => c.source === "vds");
  const [updating, setUpdating] = React.useState(false);

  const onCheckUpdate = async () => {
    setLoading(true);
    try {
      const u = await checkPluginUpdateApi();
      store.update = u || null;
      store.emit();
      if (toaster && toaster.toast) {
        toaster.toast({
          title: "VDS Control",
          body: u?.available
            ? `Nova versao v${u.latest} disponivel!`
            : `Voce ja esta na versao mais recente (v${u?.current || "1.10.0"}).`,
          duration: 4500,
        });
      }
    } finally {
      setLoading(false);
    }
  };

  const onInstallUpdate = async () => {
    setUpdating(true);
    try {
      const res = await installPluginUpdateApi();
      if (toaster && toaster.toast) {
        toaster.toast({
          title: "VDS Control",
          body: res?.ok
            ? `Atualizado para v${res.version}! Reiniciando Decky...`
            : `Erro ao atualizar: ${res?.error || "falha"}`,
          duration: 6000,
        });
      }
    } finally {
      setUpdating(false);
    }
  };

  const onManualRefresh = async () => {
    setLoading(true);
    await refreshState();
    syncHeaderDom();
    setLoading(false);
  };

  const onInstallVds = async () => {
    setLoading(true);
    const res = await installOrStartVdsApi();
    if (toaster && toaster.toast) {
      toaster.toast({
        title: "vDS Mango",
        body: res?.ok ? "vDS Mango pronto e ativo!" : `Erro: ${res?.error || "falha"}`,
        duration: 5000,
      });
    }
    await refreshState();
    setLoading(false);
  };

  const onAttach = async (addr) => {
    setLoading(true);
    const res = await attachControllerApi(addr);
    if (toaster && toaster.toast) {
      toaster.toast({
        title: "vDS Mango",
        body: res?.ok
          ? "DualSense ativado! Desligue e ligue o controle uma vez."
          : `Erro: ${res?.error || "falha"}`,
        duration: 6000,
      });
    }
    await refreshState();
    setLoading(false);
  };

  const onBuzz = async (addr) => {
    await buzzControllerApi(addr);
  };

  return h(
    "div",
    null,
    // Update Banner (shown when a newer GitHub release is available)
    update?.available &&
      h(
        DFL.PanelSection,
        { title: `Atualizacao Disponivel (v${update.latest})` },
        h(
          DFL.PanelSectionRow,
          null,
          h(
            DFL.ButtonItem,
            {
              layout: "below",
              description: update.pacman_managed
                ? `Versao atual: v${update.current} • Instalado via pacman (voce pode atualizar via pacman -Syu ou aplicar aqui)`
                : `Versao atual: v${update.current} → Nova versao: v${update.latest}`,
              disabled: updating,
              onClick: onInstallUpdate,
            },
            updating ? "Baixando e instalando..." : `Atualizar para v${update.latest}`
          )
        )
      ),

    // Setup Banner (only shown if vDS Mango is missing or stopped)
    (!store.vds_installed || !store.vds_running) &&
      h(
        DFL.PanelSection,
        { title: "Configuracao vDS Mango" },
        h(
          DFL.PanelSectionRow,
          null,
          h(
            DFL.ButtonItem,
            {
              layout: "below",
              description: !store.vds_installed
                ? "vDS Mango nao encontrado. Instale para liberar alto-falante, microfone e HD-haptics no Bluetooth."
                : "O servico vdsd esta parado.",
              disabled: loading,
              onClick: onInstallVds,
            },
            loading
              ? "Configurando..."
              : !store.vds_installed
              ? "Instalar e Ativar vDS Mango"
              : "Iniciar servico vDS Mango"
          )
        )
      ),

    // Section 1: Connected Controllers
    h(
      DFL.PanelSection,
      { title: "Controles Conectados" },
      controllers.length === 0
        ? h(
            DFL.PanelSectionRow,
            null,
            h(DFL.Field, {
              label: "Nenhum DualSense conectado",
              description: "Ligue o controle pareado no Bluetooth.",
            })
          )
        : controllers.map((c) => {
            const ps = getPowerState(c);
            const isFault = isFaultPowerState(ps);
            const bat = typeof c.battery === "number" ? c.battery : null;
            const color = getBatteryColor(bat, c.charging, settings, ps);
            const statusText = getPowerStatusLabel(ps);
            const extras = [
              c.path || c.source,
              c.firmware ? `FW ${c.firmware}` : "",
              c.source === "vds" ? (c.mic_muted ? "Mic mutado" : "Mic ativo") : "",
              c.headset ? "Headset P2" : "",
              isFault && c.hid_diag ? `HID ${c.hid_diag}` : "",
            ]
              .filter(Boolean)
              .join(" • ");
            const powerFaultBadge = isFault
              ? h(
                  "span",
                  {
                    style: {
                      fontSize: "10px",
                      color: "#f0b429",
                      fontWeight: 600,
                      marginTop: "2px",
                    },
                  },
                  "Protecao de carga ativa — bateria nao esta zerada; alerta de bateria fraca pausado."
                )
              : null;
            const fwBadge = c.firmware_update
              ? h(
                  "span",
                  {
                    style: {
                      fontSize: "11px",
                      color: "#f0b429",
                      fontWeight: 600,
                      marginTop: "2px",
                    },
                  },
                  `Update de firmware disponivel (FW ${c.latest_firmware})`
                )
              : c.firmware && c.latest_firmware
              ? h(
                  "span",
                  {
                    style: {
                      fontSize: "10px",
                      color: "#59bf40",
                      opacity: 0.9,
                      marginTop: "2px",
                    },
                  },
                  "Firmware atualizado"
                )
              : null;

            return h(
              DFL.PanelSectionRow,
              { key: c.address },
              h(
                "div",
                {
                  style: {
                    width: "100%",
                    padding: "8px 0",
                    display: "flex",
                    flexDirection: "column",
                    gap: "6px",
                  },
                },
                h(
                  "div",
                  {
                    style: {
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "center",
                    },
                  },
                  h(
                    "div",
                    { style: { display: "flex", flexDirection: "column" } },
                    h(
                      "span",
                      { style: { fontWeight: 600, fontSize: "14px" } },
                      c.hw_rev ? `${c.name} (${c.hw_rev})` : c.name
                    ),
                    h(
                      "span",
                      { style: { fontSize: "11px", opacity: 0.68 } },
                      `${statusText}${extras ? " • " + extras : ""}`
                    ),
                    powerFaultBadge,
                    fwBadge
                  ),
                  h(
                    "span",
                    {
                      style: {
                        fontSize: isFault && bat === null ? "14px" : "18px",
                        fontWeight: 700,
                        color,
                        fontVariantNumeric: "tabular-nums",
                      },
                    },
                    isFault && bat === null ? "Pausa" : bat !== null ? `${bat}%` : "--%"
                  )
                ),
                h(
                  "div",
                  {
                    style: {
                      width: "100%",
                      height: "6px",
                      borderRadius: "3px",
                      background: "rgba(255,255,255,0.12)",
                      overflow: "hidden",
                    },
                  },
                  h("div", {
                    style: {
                      width: `${isFault || bat === null ? 0 : bat}%`,
                      height: "100%",
                      background: color,
                      transition: "width 250ms ease, background 250ms ease",
                    },
                  })
                )
              )
            );
          }),
      unregistered.length > 0 &&
        unregistered.map((u) =>
          h(
            DFL.PanelSectionRow,
            { key: "unreg-" + u.address },
            h(
              DFL.ButtonItem,
              {
                layout: "below",
                description: `Novo DualSense Bluetooth (${u.address}) — ative para liberar audio e HD-haptics`,
                disabled: loading,
                onClick: () => onAttach(u.address),
              },
              "Ativar no vDS Mango"
            )
          )
        ),
      primaryVds &&
        h(
          DFL.PanelSectionRow,
          null,
          h(
            DFL.ButtonItem,
            { layout: "below", onClick: () => onBuzz(primaryVds.address) },
            "Testar vibracao"
          )
        ),
      primaryVds &&
        h(
          DFL.PanelSectionRow,
          null,
          h(
            DFL.ButtonItem,
            {
              layout: "below",
              description: "Ativa resistencia de gatilho em L2/R2 por 3,5s",
              onClick: async () => {
                if (toaster && toaster.toast) {
                  toaster.toast({
                    title: "Gatilhos Adaptaveis",
                    body: "Aperte L2 e R2 agora (ativo por 3,5s)!",
                    duration: 3500,
                  });
                }
                await testAdaptiveTriggersApi();
              },
            },
            "Testar gatilhos adaptaveis (L2/R2)"
          )
        ),
      controllers.length > 0 &&
        h(
          DFL.PanelSectionRow,
          null,
          h(DFL.DropdownItem, {
            label: "Cor da barra de LED",
            rgOptions: LIGHTBAR_OPTIONS,
            selectedOption: settings.lightbar_color || "cyan",
            onChange: (opt) => {
              const curPct =
                opt.data === "off"
                  ? 0
                  : settings.lightbar_brightness > 0
                  ? settings.lightbar_brightness
                  : 100;
              applyLightbarSynced(opt.data, curPct);
            },
          })
        ),
      controllers.length > 0 &&
        h(
          DFL.PanelSectionRow,
          null,
          h(DFL.SliderField, {
            label: "Brilho da barra de LED",
            description:
              kyty?.installed && settings.sync_kyty_lightbar !== false
                ? `PS5: 25% Escuro • 50% Medio • 100% Brilhante • Kyty (${kyty.light_brightness ?? 100}%)`
                : "Padrao Sony: 25% Escuro • 50% Medio • 100% Brilhante",
            value: settings.lightbar_brightness ?? 100,
            min: 0,
            max: 100,
            step: 5,
            showValue: true,
            valueSuffix: "%",
            onChange: (v) => {
              const preset =
                v === 0
                  ? "off"
                  : settings.lightbar_color === "off"
                  ? "cyan"
                  : settings.lightbar_color || "cyan";
              applyLightbarSynced(preset, v);
            },
          })
        ),
      controllers.length > 0 &&
        kyty?.installed &&
        h(
          DFL.PanelSectionRow,
          null,
          h(DFL.ToggleField, {
            label: "Sincronizar brilho com KytyPS5",
            description:
              settings.sync_kyty_lightbar !== false
                ? `Automatico — KytyPS5 em ${kyty.light_brightness ?? 100}% (min. 10% no Kyty)`
                : "Desligado — brilho independente do KytyPS5",
            checked: settings.sync_kyty_lightbar !== false,
            onChange: (v) => updateSetting("sync_kyty_lightbar", v),
          })
        ),
      controllers.length > 0 &&
        h(
          DFL.PanelSectionRow,
          null,
          h(
            DFL.ButtonItem,
            { layout: "below", onClick: () => testLightbarApi() },
            "Testar barra de LED (glow)"
          )
        ),
      (controllers.length > 0 || audio) &&
        h(
          DFL.PanelSectionRow,
          null,
          h(
            DFL.ButtonItem,
            {
              layout: "below",
              description: "Sony oficial: Haptics 100%, Speaker 85% (Kyty 100%), Mic 100%, LED 100%, Overdrive OFF",
              onClick: async () => {
                const nextSettings = {
                  ...store.settings,
                  speaker_boost: false,
                  speaker_pre_gain: 2,
                  mic_boost: false,
                  mic_hw_gain: 32,
                  headphone_boost: false,
                  headphone_hw_gain: 102,
                };
                store.settings = nextSettings;
                store.emit();
                try {
                  const saved = await setSettingsApi(nextSettings);
                  if (saved && typeof saved === "object") {
                    store.settings = { ...store.settings, ...saved };
                    store.emit();
                  }
                } catch (e) {
                  console.error("VDS Control PS5 defaults settings error", e);
                }
                if (controllers.length > 0) {
                  applyHwAudioGainsApi(2, 102, 32, false).catch(() => {});
                }
                if (audio) {
                  updateAudioVolumes(85, 100, true);
                  if (audio.mic_source) {
                    updateMicVolume(100);
                  }
                }
                if (controllers.length > 0) {
                  const preset =
                    settings.lightbar_color && settings.lightbar_color !== "off"
                      ? settings.lightbar_color
                      : "ps5_blue";
                  applyLightbarSynced(preset, 100);
                }
                if (primaryVds && primaryVds.audio_buffer !== 64) {
                  updateControllerVds(primaryVds, { audio_buffer: 64 });
                }
                if (toaster && toaster.toast) {
                  try {
                    toaster.toast({
                      title: "Padrao PS5 (Sony) aplicado",
                      body: "Haptics 100% • Speaker 85% (Kyty 100%) • Mic 100% • LED 100% • Overdrive OFF",
                      duration: 4500,
                    });
                  } catch {}
                }
              },
            },
            "Aplicar Padrao PS5 (Fabrica)"
          )
        ),
      h(
        DFL.PanelSectionRow,
        null,
        h(
          DFL.ButtonItem,
          { layout: "below", disabled: loading, onClick: onManualRefresh },
          loading ? "Atualizando..." : "Atualizar agora"
        )
      )
    ),

    // Section 2: Audio & Haptics (Live PipeWire + Chime!)
    audio &&
      h(
        DFL.PanelSection,
        { title: "Audio do Controle (Ao Vivo)" },
        h(
          DFL.PanelSectionRow,
          null,
          h(DFL.SliderField, {
            label: "Alto-falante do controle",
            description: settings.speaker_boost
              ? `ATENCAO: modo boost ativo (ate 150%) • risco de distorcao${kyty?.installed && settings.sync_kyty_speaker !== false ? ` • Kyty ${kyty.speaker_vol}%` : ""}`
              : kyty?.installed && settings.sync_kyty_speaker !== false
              ? `Teto Sony: 100% (0 dB) • Kyty nominal (${kyty.speaker_vol}%)`
              : "Teto Sony: 100% (0 dB, sem distorcao) • toca sininho",
            value: Math.min(settings.speaker_boost ? 150 : 100, audio.speaker_vol),
            min: 0,
            max: settings.speaker_boost ? 150 : 100,
            step: 5,
            showValue: true,
            valueSuffix: "%",
            onChange: (v) => updateAudioVolumes(v, audio.haptics_vol, true),
          })
        ),
        h(
          DFL.PanelSectionRow,
          null,
          h(DFL.ToggleField, {
            label: "Aumento de ganho (Alto-falante)",
            description: settings.speaker_boost
              ? "ATENCAO: libera pre-amp de hardware ate +21 dB e volume ate 150% — risco de distorcao"
              : "Desligado — padrao Sony (teto 100% / pre-amp +6 dB)",
            checked: !!settings.speaker_boost,
            onChange: async (v) => {
              if (!v) {
                applyHwAudioGains({ speaker_boost: false, speaker_pre_gain: 2 }, false);
                if (
                  audio.speaker_vol > 100 ||
                  (kyty?.installed && settings.sync_kyty_speaker !== false && (kyty.speaker_vol ?? 100) > 100)
                ) {
                  updateAudioVolumes(Math.min(100, audio.speaker_vol), audio.haptics_vol, false);
                }
              } else {
                await updateSetting("speaker_boost", true);
              }
            },
          })
        ),
        settings.speaker_boost &&
          h(
            DFL.PanelSectionRow,
            null,
            h(DFL.DropdownItem, {
              label: "Pre-amp de hardware (Alto-falante)",
              description: "Compressor/pre-amp real no chip do DualSense (toca sininho)",
              rgOptions: SPEAKER_PREGAIN_OPTIONS,
              selectedOption: Math.max(2, settings.speaker_pre_gain ?? 2),
              onChange: (opt) => applyHwAudioGains({ speaker_pre_gain: opt.data }, true),
            })
          ),
        kyty?.installed &&
          h(
            DFL.PanelSectionRow,
            null,
            h(DFL.ToggleField, {
              label: "Sincronizar alto-falante com KytyPS5",
              description:
                settings.sync_kyty_speaker !== false
                  ? `Automatico — KytyPS5 em ${kyty.speaker_vol}% (0 dB ate 100% no slider)`
                  : "Desligado — controle independente do KytyPS5 abaixo",
              checked: settings.sync_kyty_speaker !== false,
              onChange: (v) => updateSetting("sync_kyty_speaker", v),
            })
          ),
        kyty?.installed &&
          settings.sync_kyty_speaker === false &&
          h(
            DFL.PanelSectionRow,
            null,
            h(DFL.SliderField, {
              label: "Alto-falante no KytyPS5",
              description: "Ganho salvo em controllers/dualsense (padrao: 100%)",
              value: kyty.speaker_vol ?? 100,
              min: 0,
              max: 200,
              step: 10,
              showValue: true,
              valueSuffix: "%",
              onChange: (v) => updateKytySpeakerVol(v),
            })
          ),
        h(
          DFL.PanelSectionRow,
          null,
          h(DFL.SliderField, {
            label: "Ganho de HD-Haptics (Audio)",
            description: "Padrao PS5: 100% (0 dB — ganho real do DualSense)",
            value: audio.haptics_vol,
            min: 0,
            max: 100,
            step: 5,
            showValue: true,
            valueSuffix: "%",
            onChange: (v) => updateAudioVolumes(audio.speaker_vol, v, false),
          })
        ),
        h(
          DFL.PanelSectionRow,
          null,
          h(
            DFL.ButtonItem,
            { layout: "below", onClick: () => playSpeakerChimeApi() },
            "Testar som no alto-falante"
          )
        ),
        audio.mic_source &&
          h(
            DFL.PanelSectionRow,
            null,
            h(DFL.ToggleField, {
              label: "Microfone do controle",
              description: audio.mic_enabled ? "Ativo no sistema" : "Mutado",
              checked: !!audio.mic_enabled,
              onChange: async (v) => {
                store.audio = { ...store.audio, mic_enabled: v };
                store.emit();
                await setMicEnabledApi(v);
              },
            })
          ),
        audio.mic_source &&
          h(
            DFL.PanelSectionRow,
            null,
            h(DFL.SliderField, {
              label: "Volume do microfone",
              description: settings.mic_boost
                ? "ATENCAO: modo boost ativo (ate 150%) • pode gerar ruido/clipping"
                : "Padrao PS5: 100% (0 dB, sem ganho artificial)",
              value: Math.min(settings.mic_boost ? 150 : 100, audio.mic_vol ?? 100),
              min: 0,
              max: settings.mic_boost ? 150 : 100,
              step: 5,
              showValue: true,
              valueSuffix: "%",
              onChange: (v) => updateMicVolume(v),
            })
          ),
        audio.mic_source &&
          h(
            DFL.PanelSectionRow,
            null,
            h(DFL.ToggleField, {
              label: "Aumento de ganho (Microfone — controle / P2)",
              description: settings.mic_boost
                ? "ATENCAO: libera ganho de hardware ate 100% e volume ate 150% — pode gerar ruido/clipping"
                : "Desligado — padrao Sony (ganho DSP 50% / volume 100%)",
              checked: !!settings.mic_boost,
              onChange: async (v) => {
                if (!v) {
                  applyHwAudioGains({ mic_boost: false, mic_hw_gain: 32 }, false);
                  if ((audio.mic_vol ?? 100) > 100) {
                    updateMicVolume(100);
                  }
                } else {
                  await updateSetting("mic_boost", true);
                }
              },
            })
          ),
        audio.mic_source &&
          settings.mic_boost &&
          h(
            DFL.PanelSectionRow,
            null,
            h(DFL.SliderField, {
              label: "Ganho de hardware (Mic interno / P2)",
              description: "Pre-amp real do DualSense (atua no mic embutido e no mic do fone P2)",
              value: Math.round(((settings.mic_hw_gain ?? 32) / 64) * 100),
              min: 50,
              max: 100,
              step: 5,
              showValue: true,
              valueSuffix: "%",
              onChange: (pct) =>
                applyHwAudioGains(
                  { mic_hw_gain: Math.max(32, Math.min(64, Math.round((pct / 100) * 64))) },
                  false
                ),
            })
          ),
        h(
          DFL.PanelSectionRow,
          null,
          h(DFL.ToggleField, {
            label: "Troca automatica ao plugar fone (P2)",
            description:
              settings.auto_switch_headphone !== false
                ? audio.headphone_default
                  ? "Ativo — audio no fone P2 (funciona ate fora da Steam)"
                  : "Ativo — audio na TV / HDMI (funciona ate fora da Steam)"
                : "Desligado — controle manual abaixo",
            checked: settings.auto_switch_headphone !== false,
            onChange: (v) => updateSetting("auto_switch_headphone", v),
          })
        ),
        settings.auto_switch_headphone === false &&
          h(
            DFL.PanelSectionRow,
            null,
            h(DFL.ToggleField, {
              label: "Saida de fone do controle (P2)",
              description: audio.headphone_default
                ? "Audio principal indo pro fone P2 do controle"
                : "Audio principal na TV / HDMI",
              checked: !!audio.headphone_default,
              onChange: async (v) => {
                store.audio = { ...store.audio, headphone_default: v };
                store.emit();
                await setHeadphoneDefaultApi(v);
              },
            })
          ),
        h(
          DFL.PanelSectionRow,
          null,
          h(DFL.ToggleField, {
            label: "Aumento de ganho (Fone P2)",
            description: settings.headphone_boost
              ? "ATENCAO: libera amplificador interno P2 ate 100% — cuidado com volume alto nos ouvidos"
              : "Desligado — padrao Sony (amplificador P2 em 80%)",
            checked: !!settings.headphone_boost,
            onChange: async (v) => {
              if (!v) {
                applyHwAudioGains({ headphone_boost: false, headphone_hw_gain: 102 }, false);
              } else {
                await updateSetting("headphone_boost", true);
              }
            },
          })
        ),
        settings.headphone_boost &&
          h(
            DFL.PanelSectionRow,
            null,
            h(DFL.SliderField, {
              label: "Ganho de hardware (Fone P2)",
              description: "Amplificador de hardware 3,5 mm do DualSense (0x66..0x7F)",
              value: Math.round(((settings.headphone_hw_gain ?? 102) / 127) * 100),
              min: 80,
              max: 100,
              step: 5,
              showValue: true,
              valueSuffix: "%",
              onChange: (pct) =>
                applyHwAudioGains(
                  { headphone_hw_gain: Math.max(102, Math.min(127, Math.round((pct / 100) * 127))) },
                  false
                ),
            })
          )
      ),

    // Section 3: Native vDS Mango Controller Tuning
    primaryVds &&
      h(
        DFL.PanelSection,
        { title: "Ajustes DualSense (vDS Mango)" },
        h(
          DFL.PanelSectionRow,
          null,
          h(DFL.SliderField, {
            label: "Forca dos HD-Haptics",
            description: "Apenas Steam Controller emulado (DualSense real usa 100% nativo)",
            value: primaryVds.haptics_strength,
            min: 0,
            max: 100,
            step: 5,
            showValue: true,
            valueSuffix: "%",
            onChange: (v) => updateControllerVds(primaryVds, { haptics_strength: v }),
          })
        ),
        h(
          DFL.PanelSectionRow,
          null,
          h(DFL.SliderField, {
            label: "Forca do Rumble (Vibracao)",
            description: "Apenas Steam Controller emulado (DualSense real usa 100% nativo)",
            value: primaryVds.rumble_strength,
            min: 0,
            max: 100,
            step: 5,
            showValue: true,
            valueSuffix: "%",
            onChange: (v) => updateControllerVds(primaryVds, { rumble_strength: v }),
          })
        ),
        h(
          DFL.PanelSectionRow,
          null,
          h(DFL.DropdownItem, {
            label: "Latencia de audio (buffer)",
            description: "Padrao recomendado: 64 (DualSense e Steam Controller)",
            rgOptions: BUFFER_OPTIONS,
            selectedOption: primaryVds.audio_buffer,
            onChange: (opt) => updateControllerVds(primaryVds, { audio_buffer: opt.data }),
          })
        ),
        h(
          DFL.PanelSectionRow,
          null,
          h(DFL.DropdownItem, {
            label: "Clique do touchpad",
            description: "Apenas Steam Controller emulado",
            rgOptions: PAD_CLICK_OPTIONS,
            selectedOption: primaryVds.pad_click,
            onChange: (opt) => updateControllerVds(primaryVds, { pad_click: opt.data }),
          })
        )
      ),

    // Section 4: Color Theme & Custom Thresholds
    h(
      DFL.PanelSection,
      { title: "Tema & Cores da Bateria" },
      h(
        DFL.PanelSectionRow,
        null,
        h(DFL.DropdownItem, {
          label: "Tema de cor",
          rgOptions: THEME_OPTIONS,
          selectedOption: settings.color_theme || "traffic",
          onChange: (opt) => updateSetting("color_theme", opt.data),
        })
      ),
      settings.color_theme !== "steam" &&
        h(
          DFL.PanelSectionRow,
          null,
          h(DFL.SliderField, {
            label: "Amarelo a partir de",
            value: settings.yellow_threshold ?? 50,
            min: 20,
            max: 90,
            step: 5,
            showValue: true,
            valueSuffix: "%",
            onChange: (v) => updateSetting("yellow_threshold", v),
          })
        ),
      h(
        DFL.PanelSectionRow,
        null,
        h(DFL.SliderField, {
          label: "Vermelho / alerta a partir de",
          value: settings.red_threshold ?? 20,
          min: 5,
          max: 45,
          step: 5,
          showValue: true,
          valueSuffix: "%",
          onChange: (v) => updateSetting("red_threshold", v),
        })
      )
    ),

    // Section 5: Steam Top Bar Options
    h(
      DFL.PanelSection,
      { title: "Barra Superior da Steam" },
      h(
        DFL.PanelSectionRow,
        null,
        h(DFL.ToggleField, {
          label: "Mostrar na barra superior",
          checked: !!settings.show_in_header,
          onChange: (v) => updateSetting("show_in_header", v),
        })
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(DFL.ToggleField, {
          label: "Mostrar porcentagem (%)",
          checked: !!settings.show_percentage,
          onChange: (v) => updateSetting("show_percentage", v),
        })
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(DFL.DropdownItem, {
          label: "Posicao na barra",
          rgOptions: POSITION_OPTIONS,
          selectedOption: settings.header_position || "before_bell",
          onChange: (opt) => updateSetting("header_position", opt.data),
        })
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(DFL.ToggleField, {
          label: "Avisar bateria fraca",
          description: `Notificacao Steam em <= ${settings.red_threshold ?? 20}%`,
          checked: !!settings.low_battery_notify,
          onChange: (v) => updateSetting("low_battery_notify", v),
        })
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(DFL.ToggleField, {
          label: "Glow vermelho no LED (bateria fraca)",
          description: `Pulso vermelho suave a cada 60s em <= ${settings.red_threshold ?? 20}% (funciona ate em jogos do Kyty)`,
          checked: settings.low_battery_led_flash !== false,
          onChange: (v) => updateSetting("low_battery_led_flash", v),
        })
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(DFL.ToggleField, {
          label: "Avisar novo DualSense",
          description: "Popup no canto da tela ao parear novo controle",
          checked: settings.new_controller_notify !== false,
          onChange: (v) => updateSetting("new_controller_notify", v),
        })
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(DFL.ToggleField, {
          label: "Avisar atualizacoes do plugin",
          description: `Versao atual: v${update?.current || "1.10.0"}`,
          checked: settings.check_plugin_updates !== false,
          onChange: (v) => updateSetting("check_plugin_updates", v),
        })
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(
          DFL.ButtonItem,
          { layout: "below", disabled: loading || updating, onClick: onCheckUpdate },
          loading ? "Verificando..." : "Verificar atualizacoes"
        )
      )
    )
  );
}

const definePlugin = (fn) => (...args) => fn(...args);

const index = definePlugin(() => {
  loadSettings().then(() => {
    refreshState().then(() => syncHeaderDom());
  });
  let removeFastListener = null;
  try {
    if (typeof api.addEventListener === "function") {
      removeFastListener = api.addEventListener("vds_fast_state", applyFastState);
    }
  } catch {}
  const timer = setInterval(refreshState, 15000);
  const fastTimer = setInterval(async () => {
    try {
      const fast = await getFastStateApi();
      applyFastState(fast);
    } catch {}
  }, 2000);
  routerHook.addGlobalComponent("VdsBatteryGlobal", () => h(VdsBatteryGlobal));

  return {
    name: "VDS Control",
    titleView: h("div", { className: DFL.staticClasses.Title }, "VDS Control"),
    content: h(Content),
    icon: h(BatteryIconReact, { size: 18 }),
    onDismount() {
      clearInterval(timer);
      clearInterval(fastTimer);
      try {
        if (typeof removeFastListener === "function") removeFastListener();
        else if (typeof api.removeEventListener === "function") api.removeEventListener("vds_fast_state", applyFastState);
      } catch {}
      if (audioDebounceTimer) clearTimeout(audioDebounceTimer);
      if (hwGainDebounceTimer) clearTimeout(hwGainDebounceTimer);
      if (kytyVolDebounceTimer) clearTimeout(kytyVolDebounceTimer);
      if (vdsDebounceTimer) clearTimeout(vdsDebounceTimer);
      if (steamLedSaveTimer) clearTimeout(steamLedSaveTimer);
      routerHook.removeGlobalComponent("VdsBatteryGlobal");
      const spWin = getGamepadWindow();
      const slot = spWin?.document?.getElementById(SLOT_ID);
      if (slot) slot.remove();
    },
  };
});

export { index as default };
