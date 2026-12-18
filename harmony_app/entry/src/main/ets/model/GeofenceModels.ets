/**
 * 地理围栏核心数据模型（严格 ArkTS 类型定义）。
 */

export type ZoneState = 'UNKNOWN' | 'HOME' | 'AWAY';

export type GeofenceAction = 'leave_home' | 'arrive_home';

/**
 * 两种监控引擎模式（支持在 App 首页一键无缝切换）：
 * - HARDWARE_FENCE: 无感硬件地理围栏（零常驻通知栏提醒 + 硬件托管超省电 + 家庭 Wi-Fi 协同）
 * - CONTINUOUS_POWER_SAVE: 实时距离省电模式（可看实时距家米数 + 家庭 Wi-Fi 静默 + 五档自适应变频 20s~6h + 长时任务防杀）
 */
export type MonitorMode = 'HARDWARE_FENCE' | 'CONTINUOUS_POWER_SAVE';

export type PowerTier =
  'STOPPED' |
  'HARDWARE_SILENT' |
  'WIFI_SILENT' |
  'COMMUTE' |
  'MEDIUM_FAR' |
  'FAR' |
  'TRAVEL' |
  'RETURNING';

export class GeofenceConfig {
  memberName: string = '我';
  monitorMode: MonitorMode = 'HARDWARE_FENCE';
  webhookUrl: string = '';
  homeWifiSsids: string = '';
  homeLatitude: number = 0;
  homeLongitude: number = 0;
  leaveRadiusMeters: number = 1500;
  arriveRadiusMeters: number = 100;
  travelDistanceMeters: number = 100000;
  intervalSeconds: number = 20;
  monitoringEnabled: boolean = false;

  hasValidHome(): boolean {
    return (this.homeLatitude !== 0 || this.homeLongitude !== 0) &&
      Math.abs(this.homeLatitude) <= 90 &&
      Math.abs(this.homeLongitude) <= 180;
  }

  hasValidWebhook(): boolean {
    const trimmed = this.webhookUrl.trim();
    return trimmed.startsWith('https://open.feishu.cn/open-apis/bot/v2/hook/') ||
      trimmed.startsWith('https://open.larksuite.com/open-apis/bot/v2/hook/');
  }

  clone(): GeofenceConfig {
    const copy = new GeofenceConfig();
    copy.memberName = this.memberName;
    copy.monitorMode = this.monitorMode;
    copy.webhookUrl = this.webhookUrl;
    copy.homeWifiSsids = this.homeWifiSsids;
    copy.homeLatitude = this.homeLatitude;
    copy.homeLongitude = this.homeLongitude;
    copy.leaveRadiusMeters = this.leaveRadiusMeters;
    copy.arriveRadiusMeters = this.arriveRadiusMeters;
    copy.travelDistanceMeters = this.travelDistanceMeters;
    copy.intervalSeconds = this.intervalSeconds;
    copy.monitoringEnabled = this.monitoringEnabled;
    return copy;
  }
}

export class MonitorSnapshot {
  isRunning: boolean = false;
  monitorMode: MonitorMode = 'HARDWARE_FENCE';
  hardwareFenceSupported: boolean = true;
  leaveFenceId: number = -1;
  arriveFenceId: number = -1;
  zoneState: ZoneState = 'UNKNOWN';
  powerTier: PowerTier = 'STOPPED';
  currentIntervalSeconds: number = 0;
  currentWifiSsid: string = '';
  onHomeWifi: boolean = false;
  lastDistanceMeters: number = -1;
  lastAccuracyMeters: number = -1;
  lastLatitude: number = 0;
  lastLongitude: number = 0;
  lastUpdateTime: string = '尚未定位';
  lastTriggerSummary: string = '尚未触发';
  foregroundPermGranted: boolean = false;
  backgroundPermGranted: boolean = false;
  logs: Array<string> = [];

  clone(): MonitorSnapshot {
    const copy = new MonitorSnapshot();
    copy.isRunning = this.isRunning;
    copy.monitorMode = this.monitorMode;
    copy.hardwareFenceSupported = this.hardwareFenceSupported;
    copy.leaveFenceId = this.leaveFenceId;
    copy.arriveFenceId = this.arriveFenceId;
    copy.zoneState = this.zoneState;
    copy.powerTier = this.powerTier;
    copy.currentIntervalSeconds = this.currentIntervalSeconds;
    copy.currentWifiSsid = this.currentWifiSsid;
    copy.onHomeWifi = this.onHomeWifi;
    copy.lastDistanceMeters = this.lastDistanceMeters;
    copy.lastAccuracyMeters = this.lastAccuracyMeters;
    copy.lastLatitude = this.lastLatitude;
    copy.lastLongitude = this.lastLongitude;
    copy.lastUpdateTime = this.lastUpdateTime;
    copy.lastTriggerSummary = this.lastTriggerSummary;
    copy.foregroundPermGranted = this.foregroundPermGranted;
    copy.backgroundPermGranted = this.backgroundPermGranted;
    copy.logs = this.logs.slice();
    return copy;
  }
}

export interface GeofenceEventPayload {
  event: string;
  user: string;
  action: GeofenceAction;
  distance_m: number;
  source: string;
  lan_ip?: string;
  force?: boolean;
}

export interface FeishuTextContent {
  text: string;
}

export interface FeishuWebhookBody {
  msg_type: string;
  content: FeishuTextContent;
}

export interface FeishuWebhookResponse {
  code?: number;
  StatusCode?: number;
  msg?: string;
  StatusMessage?: string;
}

export interface SendResult {
  ok: boolean;
  message: string;
}
