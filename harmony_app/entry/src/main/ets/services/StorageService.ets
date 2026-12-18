import { common } from '@kit.AbilityKit';
import { preferences } from '@kit.ArkData';
import { GeofenceConfig, MonitorMode, ZoneState } from '../model/GeofenceModels';

const PREFS_NAME: string = 'remote_lamp_geofence_prefs';
const KEY_MEMBER_NAME: string = 'member_name';
const KEY_MONITOR_MODE: string = 'monitor_mode';
const KEY_WEBHOOK_URL: string = 'webhook_url';
const KEY_HOME_WIFI_SSIDS: string = 'home_wifi_ssids';
const KEY_HOME_LAT: string = 'home_latitude';
const KEY_HOME_LNG: string = 'home_longitude';
const KEY_LEAVE_RADIUS: string = 'leave_radius_m';
const KEY_ARRIVE_RADIUS: string = 'arrive_radius_m';
const KEY_TRAVEL_DISTANCE: string = 'travel_distance_m';
const KEY_INTERVAL_SEC: string = 'interval_sec';
const KEY_MONITORING: string = 'monitoring_enabled';
const KEY_ZONE_STATE: string = 'zone_state';
const KEY_LEAVE_FENCE_ID: string = 'leave_fence_id';
const KEY_ARRIVE_FENCE_ID: string = 'arrive_fence_id';
const KEY_LAST_DISPATCH_KEY: string = 'last_dispatch_key';
const KEY_LAST_DISPATCH_TS: string = 'last_dispatch_ts';
const KEY_LAST_TRIGGER_SUMMARY: string = 'last_trigger_summary';
const KEY_LAST_REPORTED_LAN_IP: string = 'last_reported_lan_ip';

export interface SavedFenceIds {
  leaveFenceId: number;
  arriveFenceId: number;
}

/**
 * 本地首选项持久化服务（兼容 UIAbilityContext 与 FenceExtensionContext）。
 */
export class StorageService {
  private context: common.Context | null = null;
  private prefs: preferences.Preferences | null = null;

  init(context: common.Context): void {
    this.context = context;
    this.prefs = preferences.getPreferencesSync(context, { name: PREFS_NAME });
  }

  /**
   * 跨进程刷新磁盘缓存：确保 UIAbility 与 FenceExtensionAbility 之间读到彼此最新写入的状态。
   */
  reloadFromDisk(): void {
    if (this.context === null) {
      return;
    }
    try {
      preferences.removePreferencesFromCacheSync(this.context, { name: PREFS_NAME });
    } catch (_err) {
      // 忽略首次无缓存异常
    }
    try {
      this.prefs = preferences.getPreferencesSync(this.context, { name: PREFS_NAME });
    } catch (_err) {
      // 保留旧引用
    }
  }

  loadConfig(): GeofenceConfig {
    const cfg = new GeofenceConfig();
    if (this.prefs === null) {
      return cfg;
    }
    cfg.memberName = String(this.prefs.getSync(KEY_MEMBER_NAME, '我'));
    const rawMode = String(this.prefs.getSync(KEY_MONITOR_MODE, 'HARDWARE_FENCE'));
    cfg.monitorMode = rawMode === 'CONTINUOUS_POWER_SAVE' ? 'CONTINUOUS_POWER_SAVE' : 'HARDWARE_FENCE';
    cfg.webhookUrl = String(this.prefs.getSync(KEY_WEBHOOK_URL, ''));
    cfg.homeWifiSsids = String(this.prefs.getSync(KEY_HOME_WIFI_SSIDS, ''));
    cfg.homeLatitude = Number(this.prefs.getSync(KEY_HOME_LAT, 0));
    cfg.homeLongitude = Number(this.prefs.getSync(KEY_HOME_LNG, 0));
    cfg.leaveRadiusMeters = Number(this.prefs.getSync(KEY_LEAVE_RADIUS, 1500));
    cfg.arriveRadiusMeters = Number(this.prefs.getSync(KEY_ARRIVE_RADIUS, 100));
    cfg.travelDistanceMeters = Number(this.prefs.getSync(KEY_TRAVEL_DISTANCE, 100000));
    cfg.intervalSeconds = Number(this.prefs.getSync(KEY_INTERVAL_SEC, 20));
    cfg.monitoringEnabled = Boolean(this.prefs.getSync(KEY_MONITORING, false));
    return cfg;
  }

  saveConfig(cfg: GeofenceConfig): void {
    if (this.prefs === null) {
      return;
    }
    this.prefs.putSync(KEY_MEMBER_NAME, cfg.memberName.trim() || '我');
    this.prefs.putSync(KEY_MONITOR_MODE, cfg.monitorMode);
    this.prefs.putSync(KEY_WEBHOOK_URL, cfg.webhookUrl.trim());
    this.prefs.putSync(KEY_HOME_WIFI_SSIDS, cfg.homeWifiSsids.trim());
    this.prefs.putSync(KEY_HOME_LAT, cfg.homeLatitude);
    this.prefs.putSync(KEY_HOME_LNG, cfg.homeLongitude);
    this.prefs.putSync(KEY_LEAVE_RADIUS, cfg.leaveRadiusMeters);
    this.prefs.putSync(KEY_ARRIVE_RADIUS, cfg.arriveRadiusMeters);
    this.prefs.putSync(KEY_TRAVEL_DISTANCE, cfg.travelDistanceMeters);
    this.prefs.putSync(KEY_INTERVAL_SEC, cfg.intervalSeconds);
    this.prefs.putSync(KEY_MONITORING, cfg.monitoringEnabled);
    this.prefs.flushSync();
  }

  saveMonitorMode(mode: MonitorMode): void {
    if (this.prefs === null) {
      return;
    }
    this.prefs.putSync(KEY_MONITOR_MODE, mode);
    this.prefs.flushSync();
  }

  loadZoneState(): ZoneState {
    if (this.prefs === null) {
      return 'UNKNOWN';
    }
    const raw = String(this.prefs.getSync(KEY_ZONE_STATE, 'UNKNOWN'));
    if (raw === 'HOME' || raw === 'AWAY') {
      return raw;
    }
    return 'UNKNOWN';
  }

  saveZoneState(state: ZoneState): void {
    if (this.prefs === null) {
      return;
    }
    this.prefs.putSync(KEY_ZONE_STATE, state);
    this.prefs.flushSync();
  }

  loadFenceIds(): SavedFenceIds {
    if (this.prefs === null) {
      return { leaveFenceId: -1, arriveFenceId: -1 };
    }
    return {
      leaveFenceId: Number(this.prefs.getSync(KEY_LEAVE_FENCE_ID, -1)),
      arriveFenceId: Number(this.prefs.getSync(KEY_ARRIVE_FENCE_ID, -1))
    };
  }

  saveFenceIds(leaveFenceId: number, arriveFenceId: number): void {
    if (this.prefs === null) {
      return;
    }
    this.prefs.putSync(KEY_LEAVE_FENCE_ID, leaveFenceId);
    this.prefs.putSync(KEY_ARRIVE_FENCE_ID, arriveFenceId);
    this.prefs.flushSync();
  }

  loadLastTriggerSummary(): string {
    if (this.prefs === null) {
      return '尚未触发';
    }
    return String(this.prefs.getSync(KEY_LAST_TRIGGER_SUMMARY, '尚未触发'));
  }

  saveLastTriggerSummary(summary: string): void {
    if (this.prefs === null) {
      return;
    }
    this.prefs.putSync(KEY_LAST_TRIGGER_SUMMARY, summary);
    this.prefs.flushSync();
  }

  loadLastReportedLanIp(): string {
    if (this.prefs === null) {
      return '';
    }
    return String(this.prefs.getSync(KEY_LAST_REPORTED_LAN_IP, ''));
  }

  saveLastReportedLanIp(ip: string): void {
    if (this.prefs === null) {
      return;
    }
    this.prefs.putSync(KEY_LAST_REPORTED_LAN_IP, ip.trim());
    this.prefs.flushSync();
  }

  /**
   * 跨 UIAbility 与 FenceExtensionAbility 共享去重：防止主进程存活时两边重复发送同一围栏动作。
   */
  isRecentlyDispatched(actionKey: string, windowMs: number = 15000): boolean {
    if (this.prefs === null) {
      return false;
    }
    const lastKey = String(this.prefs.getSync(KEY_LAST_DISPATCH_KEY, ''));
    const lastTs = Number(this.prefs.getSync(KEY_LAST_DISPATCH_TS, 0));
    const now = Date.now();
    return lastKey === actionKey && (now - lastTs) < windowMs;
  }

  markDispatched(actionKey: string): void {
    if (this.prefs === null) {
      return;
    }
    this.prefs.putSync(KEY_LAST_DISPATCH_KEY, actionKey);
    this.prefs.putSync(KEY_LAST_DISPATCH_TS, Date.now());
    this.prefs.flushSync();
  }
}
