import { common, wantAgent, WantAgent } from '@kit.AbilityKit';
import { backgroundTaskManager } from '@kit.BackgroundTasksKit';
import { BusinessError } from '@kit.BasicServicesKit';
import { geoLocationManager } from '@kit.LocationKit';
import { hilog } from '@kit.PerformanceAnalysisKit';
import {
  GeofenceAction,
  GeofenceConfig,
  MonitorMode,
  MonitorSnapshot,
  PowerTier,
  SendResult,
  ZoneState
} from '../model/GeofenceModels';
import { FeishuWebhookService } from './FeishuWebhookService';
import { PermissionService } from './PermissionService';
import { StorageService } from './StorageService';
import { WifiService } from './WifiService';

const LOG_DOMAIN: number = 0x1024;
const LOG_TAG: string = 'RemoteLampGeo';
const EARTH_RADIUS_METERS: number = 6371000;
const MAX_ACCEPTABLE_ACCURACY_M: number = 500;
const CONSECUTIVE_CONFIRM_COUNT: number = 2;
const MAX_LOG_ITEMS: number = 30;

// 硬件围栏单次注册有效期（约 24.8 天，32 位有符号毫秒安全上限，每次启动自动续期）
const HARDWARE_FENCE_EXPIRATION_MS: number = 2147483647;

// 距离自适应降频档位常量（实时距离省电模式）
const COMMUTE_MAX_DISTANCE_M: number = 8000;
const MEDIUM_FAR_MAX_DISTANCE_M: number = 30000;
const MEDIUM_FAR_INTERVAL_SEC: number = 120; // 2 分钟
const FAR_INTERVAL_SEC: number = 600; // 10 分钟
const TRAVEL_INTERVAL_SEC: number = 21600; // 6 小时（>100km 长途旅游）
const RETURN_DETECT_DELTA_M: number = 5000;
const RETURN_DETECT_RATIO: number = 0.08;

interface TierDecision {
  tier: PowerTier;
  intervalSeconds: number;
}

export type SnapshotListener = (snapshot: MonitorSnapshot) => void;

/**
 * 双模式地理围栏监控引擎（单例）。
 *
 * 模式 A（HARDWARE_FENCE，无感硬件围栏，默认推荐）：
 * - 向系统 GNSS 芯片注册「外圈 3500m EXIT」与「内圈 2500m ENTER」双同心圆围栏；
 * - 不启动后台长时任务，通知栏 100% 无常驻提醒，功耗极低；
 * - 叠加家庭 Wi-Fi 监听，回家连上 Wi-Fi 立刻同步在家状态。
 *
 * 模式 B（CONTINUOUS_POWER_SAVE，实时距离省电模式）：
 * - 在家连上家庭 Wi-Fi 时自动停掉定位与长时任务（0 定位耗电、0 通知）；
 * - 离开家 Wi-Fi 后启用官方 LOW_POWER_CONSUMPTION 低功耗融合定位 + 五档距离自适应变频（20s/2m/10m/6h）+ 返程加速；
 * - 支持实时查看距家米数，适合首次调试或室内/高楼 GNSS 信号弱时切换使用。
 */
export class GeofenceMonitorService {
  private static instance: GeofenceMonitorService | null = null;

  private context: common.UIAbilityContext | null = null;
  private storage: StorageService = new StorageService();
  private wifiService: WifiService = new WifiService();
  private config: GeofenceConfig = new GeofenceConfig();
  private snapshot: MonitorSnapshot = new MonitorSnapshot();
  private listeners: Array<SnapshotListener> = [];

  private pendingTargetZone: ZoneState = 'UNKNOWN';
  private pendingHitCount: number = 0;
  private isSendingTrigger: boolean = false;
  private isSyncingHomeWifi: boolean = false;
  private locationCallback: ((location: geoLocationManager.Location) => void) | null = null;
  private activeLocationInterval: number = 0;
  private bgTaskActive: boolean = false;
  private farPeakDistanceMeters: number = 0;

  static getInstance(): GeofenceMonitorService {
    if (GeofenceMonitorService.instance === null) {
      GeofenceMonitorService.instance = new GeofenceMonitorService();
    }
    return GeofenceMonitorService.instance;
  }

  init(context: common.UIAbilityContext): void {
    this.context = context;
    this.storage.init(context);
    this.config = this.storage.loadConfig();
    this.snapshot.monitorMode = this.config.monitorMode;
    this.snapshot.zoneState = this.storage.loadZoneState();
    this.snapshot.lastTriggerSummary = this.storage.loadLastTriggerSummary();
    const savedIds = this.storage.loadFenceIds();
    this.snapshot.leaveFenceId = savedIds.leaveFenceId;
    this.snapshot.arriveFenceId = savedIds.arriveFenceId;

    try {
      this.snapshot.hardwareFenceSupported = geoLocationManager.isGnssFenceServiceSupported();
    } catch (_err) {
      this.snapshot.hardwareFenceSupported = false;
    }

    this.refreshPermissionStatus();
    this.refreshWifiSnapshot();
    this.appendLog(
      `服务初始化完成（成员：${this.config.memberName}，模式：${GeofenceMonitorService.modeDisplayName(this.config.monitorMode)}）`
    );

    if (this.config.monitoringEnabled && this.config.hasValidHome() && this.config.hasValidWebhook()) {
      this.startMonitoring().catch((err: BusinessError) => {
        this.appendLog(`自动恢复监控失败: ${err.message}`);
      });
    }
  }

  getContext(): common.UIAbilityContext | null {
    return this.context;
  }

  getConfig(): GeofenceConfig {
    return this.config.clone();
  }

  getSnapshot(): MonitorSnapshot {
    return this.snapshot.clone();
  }

  subscribe(listener: SnapshotListener): void {
    if (this.listeners.indexOf(listener) === -1) {
      this.listeners.push(listener);
    }
    listener(this.snapshot.clone());
  }

  unsubscribe(listener: SnapshotListener): void {
    const idx = this.listeners.indexOf(listener);
    if (idx >= 0) {
      this.listeners.splice(idx, 1);
    }
  }

  refreshPermissionStatus(): void {
    const status = PermissionService.checkStatus();
    this.snapshot.foregroundPermGranted = status.foregroundGranted;
    this.snapshot.backgroundPermGranted = status.backgroundGranted;
    this.notifyListeners();
  }

  /**
   * App 切回前台时调用：
   * 1. 跨进程重载磁盘缓存，同步后台 FenceExtensionAbility 写回的最新状态与上报摘要；
   * 2. 刷新权限状态；
   * 3. 若监控运行中，立即重检当前家庭 Wi-Fi 并在需要时自动向服务端同步在家状态。
   */
  onAppForeground(): void {
    this.storage.reloadFromDisk();
    const persistedZone = this.storage.loadZoneState();
    const persistedSummary = this.storage.loadLastTriggerSummary();
    if (persistedZone !== this.snapshot.zoneState) {
      this.snapshot.zoneState = persistedZone;
      this.appendLog(`🔄 已同步后台围栏更新状态 -> ${persistedZone}`);
    }
    if (persistedSummary !== this.snapshot.lastTriggerSummary) {
      this.snapshot.lastTriggerSummary = persistedSummary;
    }
    this.refreshPermissionStatus();
    if (this.snapshot.isRunning) {
      this.evaluateWifiStateAndSwitch().catch((err: BusinessError) => {
        this.appendLog(`前台 Wi-Fi 复核异常: ${err.message}`);
      });
    } else {
      this.refreshWifiSnapshot();
    }
  }

  async refreshWifiSnapshot(): Promise<string> {
    const ssid = await WifiService.getCurrentSsid();
    this.snapshot.currentWifiSsid = ssid;
    this.snapshot.onHomeWifi = WifiService.matchesHomeWifi(ssid, this.config.homeWifiSsids);
    this.notifyListeners();
    return ssid;
  }

  /**
   * 随时在「无感硬件围栏」与「实时距离省电」之间无缝切换。
   */
  async switchMonitorMode(newMode: MonitorMode): Promise<string> {
    if (this.config.monitorMode === newMode) {
      return '';
    }
    const wasRunning = this.snapshot.isRunning;
    if (wasRunning) {
      await this.stopMonitoring();
    }
    this.config.monitorMode = newMode;
    this.snapshot.monitorMode = newMode;
    this.storage.saveMonitorMode(newMode);
    this.appendLog(`已切换运行模式：${GeofenceMonitorService.modeDisplayName(newMode)}`);
    this.notifyListeners();

    if (wasRunning) {
      return await this.startMonitoring();
    }
    return '';
  }

  updateConfig(newConfig: GeofenceConfig): string {
    if (!newConfig.memberName.trim()) {
      return '成员名称不能为空（例如填「我」或「老婆」，需与服务端 devices.yaml 一致）';
    }
    if (newConfig.leaveRadiusMeters <= newConfig.arriveRadiusMeters) {
      return '离家阈值必须大于回家阈值（建议至少保留 500m 缓冲带，例如 3500m / 2500m）';
    }
    if (newConfig.travelDistanceMeters < 35000) {
      return '长途旅游降频距离建议不少于 35000 米（默认 100000 米即 100km）';
    }
    if (newConfig.intervalSeconds < 5 || newConfig.intervalSeconds > 300) {
      return '通勤基础定位间隔建议设置在 5 ~ 300 秒之间（推荐 20 秒）';
    }

    const needRebuildHardwareFence = this.snapshot.isRunning &&
      this.config.monitorMode === 'HARDWARE_FENCE' &&
      (this.config.homeLatitude !== newConfig.homeLatitude ||
        this.config.homeLongitude !== newConfig.homeLongitude ||
        this.config.leaveRadiusMeters !== newConfig.leaveRadiusMeters ||
        this.config.arriveRadiusMeters !== newConfig.arriveRadiusMeters);

    this.config = newConfig.clone();
    this.config.monitoringEnabled = this.snapshot.isRunning;
    this.snapshot.monitorMode = this.config.monitorMode;
    this.storage.saveConfig(this.config);
    this.pendingTargetZone = 'UNKNOWN';
    this.pendingHitCount = 0;
    this.appendLog(
      `配置已保存：成员=${this.config.memberName} | 离家>${this.config.leaveRadiusMeters}m / 回家<${this.config.arriveRadiusMeters}m`
    );

    if (needRebuildHardwareFence) {
      this.registerHardwareGeofences().catch((err: BusinessError) => {
        this.appendLog(`更新硬件围栏参数异常: ${err.message}`);
      });
    } else if (this.snapshot.isRunning) {
      this.evaluateWifiStateAndSwitch().catch((err: BusinessError) => {
        this.appendLog(`更新 Wi-Fi 状态评估异常: ${err.message}`);
      });
    } else {
      this.refreshWifiSnapshot();
    }
    return '';
  }

  resetZoneState(state: ZoneState): void {
    this.snapshot.zoneState = state;
    this.pendingTargetZone = 'UNKNOWN';
    this.pendingHitCount = 0;
    this.farPeakDistanceMeters = 0;
    this.storage.saveZoneState(state);
    this.appendLog(`已手动标定本机状态为: ${state}`);
    this.notifyListeners();
  }

  async fetchCurrentLocationOnce(): Promise<geoLocationManager.Location> {
    if (this.context === null) {
      throw new Error('应用上下文尚未初始化');
    }
    this.refreshPermissionStatus();
    if (!this.snapshot.foregroundPermGranted) {
      const ok = await PermissionService.requestForegroundLocation(this.context);
      this.refreshPermissionStatus();
      if (!ok) {
        throw new Error('请先授予精准定位权限');
      }
    }
    if (!geoLocationManager.isLocationEnabled()) {
      throw new Error('请先在手机控制中心开启「位置信息/定位服务」开关');
    }

    const request: geoLocationManager.SingleLocationRequest = {
      locatingPriority: geoLocationManager.LocatingPriority.PRIORITY_ACCURACY,
      locatingTimeoutMs: 12000
    };
    const loc = await geoLocationManager.getCurrentLocation(request);
    this.appendLog(
      `获取当前位置成功: ${loc.latitude.toFixed(6)}, ${loc.longitude.toFixed(6)} (精度 ${Math.round(loc.accuracy)}m)`
    );
    return loc;
  }

  /**
   * 按当前选定模式启动围栏监控。
   */
  async startMonitoring(): Promise<string> {
    if (this.snapshot.isRunning) {
      return '监控已在运行中';
    }
    if (this.context === null) {
      return '应用上下文尚未初始化';
    }
    if (!this.config.hasValidWebhook()) {
      return '请先填写有效的飞书自定义机器人 Webhook 地址并保存';
    }
    if (!this.config.hasValidHome()) {
      return '请先设置家庭经纬度坐标（建议在家点击「一键设为当前位置」）';
    }

    this.refreshPermissionStatus();
    if (!this.snapshot.foregroundPermGranted) {
      const granted = await PermissionService.requestForegroundLocation(this.context);
      this.refreshPermissionStatus();
      if (!granted) {
        return '未获得前台定位权限，无法启动围栏监控';
      }
    }
    if (!geoLocationManager.isLocationEnabled()) {
      return '系统位置服务未开启，请先打开手机定位开关';
    }

    this.snapshot.isRunning = true;
    this.snapshot.monitorMode = this.config.monitorMode;
    this.config.monitoringEnabled = true;
    this.storage.saveConfig(this.config);
    this.pendingTargetZone = 'UNKNOWN';
    this.pendingHitCount = 0;
    this.farPeakDistanceMeters = 0;

    // 两种模式都启用家庭 Wi-Fi 协同监听
    this.wifiService.subscribe((_connected: boolean, _ssid: string) => {
      if (!this.snapshot.isRunning) {
        return;
      }
      this.evaluateWifiStateAndSwitch().catch((err: BusinessError) => {
        this.appendLog(`Wi-Fi 切换处理异常: ${err.message}`);
      });
    });

    if (this.config.monitorMode === 'HARDWARE_FENCE') {
      // 无感硬件围栏模式：零长时任务、零常驻通知！
      const fenceErr = await this.registerHardwareGeofences();
      if (fenceErr) {
        await this.stopMonitoring();
        return fenceErr;
      }
      await this.evaluateWifiStateAndSwitch();
    } else {
      // 实时距离省电模式
      const errMsg = await this.evaluateWifiStateAndSwitch();
      if (errMsg) {
        await this.stopMonitoring();
        return errMsg;
      }
    }

    if (!this.snapshot.backgroundPermGranted) {
      this.appendLog('⚠️ 建议点击上方按钮开启「始终允许」后台定位，确保离家锁屏后正常触发');
    }
    this.notifyListeners();
    return '';
  }

  /**
   * 彻底停止一切围栏、Wi-Fi 监听、定位与后台长时任务（0 耗电）。
   */
  async stopMonitoring(): Promise<void> {
    this.wifiService.unsubscribe();
    await this.stopLocationPolling();
    await this.unregisterHardwareGeofences();

    this.snapshot.isRunning = false;
    this.snapshot.powerTier = 'STOPPED';
    this.snapshot.currentIntervalSeconds = 0;
    this.config.monitoringEnabled = false;
    this.storage.saveConfig(this.config);
    this.pendingTargetZone = 'UNKNOWN';
    this.pendingHitCount = 0;
    this.farPeakDistanceMeters = 0;
    this.appendLog('已彻底暂停监控（休假/零耗电状态）');
    this.notifyListeners();
  }

  async sendManualCommand(text: string): Promise<SendResult> {
    const res = await FeishuWebhookService.sendTextCommand(this.config.webhookUrl, text);
    this.appendLog(`手动指令「${text}」-> ${res.ok ? '成功' : '失败'}: ${res.message}`);
    return res;
  }

  async sendManualGeofence(action: GeofenceAction, distanceMeters: number): Promise<SendResult> {
    const res = await FeishuWebhookService.sendGeofenceEvent(
      this.config.webhookUrl,
      this.config.memberName,
      action,
      distanceMeters,
      'geofence',
      true
    );
    const label = action === 'leave_home' ? `模拟「${this.config.memberName}」离家` : `模拟「${this.config.memberName}」回家`;
    this.snapshot.lastTriggerSummary = `${this.nowClock()} ${label}: ${res.ok ? '✅ 已发送' : '❌ ' + res.message}`;
    this.storage.saveLastTriggerSummary(this.snapshot.lastTriggerSummary);
    this.appendLog(`${label} (${distanceMeters}m) -> ${res.ok ? '成功' : '失败'}: ${res.message}`);
    this.notifyListeners();
    return res;
  }

  // ==================== 模式 A：无感硬件 GNSS 地理围栏（零常驻通知） ====================

  private async registerHardwareGeofences(): Promise<string> {
    let supported = false;
    try {
      supported = geoLocationManager.isGnssFenceServiceSupported();
    } catch (_err) {
      supported = false;
    }
    this.snapshot.hardwareFenceSupported = supported;
    if (!supported) {
      return '当前设备不支持硬件 GNSS 地理围栏，请切换为「实时距离省电模式」使用';
    }

    // 先清理可能存在的旧围栏，避免重复注册
    await this.unregisterHardwareGeofences();

    // 1. 注册外圈围栏（离家 > leaveRadiusMeters 触发 EXIT）
    const leaveFence: geoLocationManager.Geofence = {
      latitude: this.config.homeLatitude,
      longitude: this.config.homeLongitude,
      radius: this.config.leaveRadiusMeters,
      expiration: HARDWARE_FENCE_EXPIRATION_MS,
      coordinateSystemType: geoLocationManager.CoordinateSystemType.WGS84
    };
    const leaveReq: geoLocationManager.GnssGeofenceRequest = {
      geofence: leaveFence,
      monitorTransitionEvents: [
        geoLocationManager.GeofenceTransitionEvent.GEOFENCE_TRANSITION_EVENT_EXIT
      ],
      fenceExtensionAbilityName: 'RemoteLampFenceExtension',
      geofenceTransitionCallback: (err: BusinessError, transition: geoLocationManager.GeofenceTransition): void => {
        this.handleHardwareFenceEvent('leave_home', err, transition);
      }
    };

    // 2. 注册内圈围栏（回家 < arriveRadiusMeters 触发 ENTER）
    const arriveFence: geoLocationManager.Geofence = {
      latitude: this.config.homeLatitude,
      longitude: this.config.homeLongitude,
      radius: this.config.arriveRadiusMeters,
      expiration: HARDWARE_FENCE_EXPIRATION_MS,
      coordinateSystemType: geoLocationManager.CoordinateSystemType.WGS84
    };
    const arriveReq: geoLocationManager.GnssGeofenceRequest = {
      geofence: arriveFence,
      monitorTransitionEvents: [
        geoLocationManager.GeofenceTransitionEvent.GEOFENCE_TRANSITION_EVENT_ENTER
      ],
      fenceExtensionAbilityName: 'RemoteLampFenceExtension',
      geofenceTransitionCallback: (err: BusinessError, transition: geoLocationManager.GeofenceTransition): void => {
        this.handleHardwareFenceEvent('arrive_home', err, transition);
      }
    };

    try {
      const leaveId: number = await geoLocationManager.addGnssGeofence(leaveReq);
      const arriveId: number = await geoLocationManager.addGnssGeofence(arriveReq);
      this.snapshot.leaveFenceId = leaveId;
      this.snapshot.arriveFenceId = arriveId;
      this.snapshot.powerTier = 'HARDWARE_SILENT';
      this.snapshot.currentIntervalSeconds = 0;
      this.storage.saveFenceIds(leaveId, arriveId);
      this.appendLog(
        `✅ 无感硬件围栏已注册（零常驻通知 + Extension按需防杀）：离家圈 ${this.config.leaveRadiusMeters}m [ID=${leaveId}]，回家圈 ${this.config.arriveRadiusMeters}m [ID=${arriveId}]`
      );
      this.notifyListeners();
      return '';
    } catch (error) {
      const err = error as BusinessError;
      await this.unregisterHardwareGeofences();
      const msg = `注册硬件 GNSS 围栏失败 (${err.code}): ${err.message}，可尝试切换至「实时距离省电模式」`;
      this.appendLog(msg);
      return msg;
    }
  }

  private async unregisterHardwareGeofences(): Promise<void> {
    const idsToRemove: Array<number> = [];
    if (this.snapshot.leaveFenceId >= 0) {
      idsToRemove.push(this.snapshot.leaveFenceId);
    }
    if (this.snapshot.arriveFenceId >= 0) {
      idsToRemove.push(this.snapshot.arriveFenceId);
    }
    for (let i = 0; i < idsToRemove.length; i++) {
      try {
        await geoLocationManager.removeGnssGeofence(idsToRemove[i]);
      } catch (_err) {
        // 忽略已过期或已移除的围栏错误
      }
    }
    this.snapshot.leaveFenceId = -1;
    this.snapshot.arriveFenceId = -1;
    this.storage.saveFenceIds(-1, -1);
  }

  private handleHardwareFenceEvent(
    action: GeofenceAction,
    err: BusinessError,
    transition: geoLocationManager.GeofenceTransition
  ): void {
    if (err && err.code !== 0) {
      this.appendLog(`硬件围栏回调异常 (${err.code}): ${err.message}`);
      this.notifyListeners();
      return;
    }
    if (!transition) {
      return;
    }

    const expectedEvent = action === 'leave_home'
      ? geoLocationManager.GeofenceTransitionEvent.GEOFENCE_TRANSITION_EVENT_EXIT
      : geoLocationManager.GeofenceTransitionEvent.GEOFENCE_TRANSITION_EVENT_ENTER;
    if (transition.transitionEvent !== expectedEvent) {
      return;
    }

    this.storage.reloadFromDisk();
    this.snapshot.zoneState = this.storage.loadZoneState();
    this.snapshot.lastTriggerSummary = this.storage.loadLastTriggerSummary();

    const targetZone: ZoneState = action === 'leave_home' ? 'AWAY' : 'HOME';
    const reportDistance = action === 'leave_home' ? this.config.leaveRadiusMeters : this.config.arriveRadiusMeters;
    this.snapshot.lastUpdateTime = this.nowClock();
    this.snapshot.lastDistanceMeters = reportDistance;

    // 硬件围栏本身是边沿触发，不做本地 zoneState 拦截（防止漏报一次回家后永久死锁离家）；
    // 仅保留 15 秒跨进程去重，由 Ubuntu 服务端结合实时 Wi-Fi 统一裁决。
    const dispatchKey = `${this.config.memberName}:${action}`;
    if (this.storage.isRecentlyDispatched(dispatchKey, 15000)) {
      this.appendLog(`硬件围栏 ${action} 已由后台 Extension 处理，跳过重复上报`);
      this.notifyListeners();
      return;
    }

    // 若连着家庭 Wi-Fi 时偶发卫星漂移 EXIT，拦截保护不误关灯！
    if (action === 'leave_home' && this.snapshot.onHomeWifi) {
      this.appendLog('🛡️ 硬件围栏触发 EXIT，但本机正连着家庭 Wi-Fi，判定为室内漂移已拦截');
      this.notifyListeners();
      return;
    }

    if (this.isSendingTrigger) {
      return;
    }
    this.isSendingTrigger = true;
    this.storage.markDispatched(dispatchKey);

    const actionText = action === 'leave_home' ? '无感围栏离家' : '无感围栏回家';
    const lanIp = (action === 'arrive_home' && this.snapshot.onHomeWifi) ? WifiService.getCurrentIpv4() : '';
    this.appendLog(`🛰️ 触发「${actionText}」（ID=${transition.geofenceId}），正在通知飞书...`);

    FeishuWebhookService.sendGeofenceEvent(
      this.config.webhookUrl,
      this.config.memberName,
      action,
      reportDistance,
      'gnss_fence',
      false,
      lanIp
    )
      .then((res: SendResult) => {
        if (res.ok) {
          this.snapshot.zoneState = targetZone;
          this.storage.saveZoneState(targetZone);
          this.snapshot.lastTriggerSummary = `${this.nowClock()} ✅ ${actionText}`;
          this.storage.saveLastTriggerSummary(this.snapshot.lastTriggerSummary);
          this.appendLog(`✅ ${actionText}已送达飞书`);
        } else {
          this.snapshot.lastTriggerSummary = `${this.nowClock()} ❌ ${actionText}失败: ${res.message}`;
          this.storage.saveLastTriggerSummary(this.snapshot.lastTriggerSummary);
          this.appendLog(`❌ ${actionText}失败: ${res.message}`);
        }
        this.notifyListeners();
      })
      .finally(() => {
        this.isSendingTrigger = false;
      });
  }

  // ==================== 家庭 Wi-Fi 协同与模式 B（实时距离省电引擎） ====================

  private async evaluateWifiStateAndSwitch(): Promise<string> {
    const ssid = await WifiService.getCurrentSsid();
    const isHomeWifi = WifiService.matchesHomeWifi(ssid, this.config.homeWifiSsids);
    this.snapshot.currentWifiSsid = ssid;
    this.snapshot.onHomeWifi = isHomeWifi;

    if (isHomeWifi) {
      if (this.config.monitorMode === 'CONTINUOUS_POWER_SAVE') {
        await this.stopLocationPolling();
        this.snapshot.powerTier = 'WIFI_SILENT';
      } else {
        // 无感硬件围栏模式下也显示处于家庭 Wi-Fi 协同静默保护中
        this.snapshot.powerTier = 'WIFI_SILENT';
      }
      this.snapshot.currentIntervalSeconds = 0;
      this.snapshot.lastDistanceMeters = 0;
      this.snapshot.lastAccuracyMeters = 0;
      this.snapshot.lastUpdateTime = this.nowClock();
      this.pendingTargetZone = 'UNKNOWN';
      this.pendingHitCount = 0;
      this.farPeakDistanceMeters = 0;

      this.storage.reloadFromDisk();
      const prevZone = this.storage.loadZoneState();
      const lanIp = WifiService.getCurrentIpv4();
      const lastLanIp = this.storage.loadLastReportedLanIp();
      const ipChanged = lanIp.length > 0 && lanIp !== lastLanIp;

      this.snapshot.zoneState = 'HOME';
      this.storage.saveZoneState('HOME');
      this.appendLog(`📶 已连接家庭 Wi-Fi「${ssid}」${lanIp ? ' (' + lanIp + ')' : ''}，进入零定位静默状态`);

      if ((prevZone !== 'HOME' || ipChanged) && this.config.hasValidWebhook() && !this.isSyncingHomeWifi) {
        this.isSyncingHomeWifi = true;
        FeishuWebhookService.sendGeofenceEvent(
          this.config.webhookUrl,
          this.config.memberName,
          'arrive_home',
          0,
          'home_wifi',
          false,
          lanIp
        ).then((res: SendResult) => {
          if (res.ok) {
            if (lanIp.length > 0) {
              this.storage.saveLastReportedLanIp(lanIp);
            }
            if (prevZone !== 'HOME') {
              this.snapshot.lastTriggerSummary = `${this.nowClock()} ✅ 家庭 Wi-Fi 同步在家`;
              this.storage.saveLastTriggerSummary(this.snapshot.lastTriggerSummary);
            }
            this.appendLog(
              `已向服务端同步「${this.config.memberName}」家庭 Wi-Fi 在家状态${lanIp ? ' (自动同步IP: ' + lanIp + ')' : ''}`
            );
            this.notifyListeners();
          }
        }).finally(() => {
          this.isSyncingHomeWifi = false;
        });
      }
      this.notifyListeners();
      return '';
    }

    // 离开家庭 Wi-Fi：
    if (this.config.monitorMode === 'HARDWARE_FENCE') {
      // 无感硬件围栏已由 GNSS 芯片托管，不启动长时任务、不弹常驻通知
      this.snapshot.powerTier = 'HARDWARE_SILENT';
      this.snapshot.currentIntervalSeconds = 0;
      this.appendLog('🛰️ 已离开家庭 Wi-Fi，由无感硬件地理围栏持续守护（零常驻通知）');
      this.notifyListeners();
      return '';
    }

    // 模式 B：唤醒低功耗融合定位轮询
    if (!geoLocationManager.isLocationEnabled()) {
      this.appendLog('⚠️ 已离开家庭 Wi-Fi，但系统位置服务开关未开启');
      this.notifyListeners();
      return '系统位置服务未开启，请先打开手机定位开关';
    }

    if (this.locationCallback === null) {
      const reason = ssid ? `当前连接外部 Wi-Fi「${ssid}」` : '当前未连接家庭 Wi-Fi';
      this.appendLog(`📡 ${reason}，唤醒低功耗距离监测（${this.config.intervalSeconds}s）`);
      return await this.startOrUpdateLocationPolling('COMMUTE', this.config.intervalSeconds);
    }

    this.notifyListeners();
    return '';
  }

  private async startOrUpdateLocationPolling(tier: PowerTier, intervalSec: number): Promise<string> {
    if (this.context === null) {
      return '应用上下文尚未初始化';
    }

    if (!this.bgTaskActive) {
      await this.startContinuousBackgroundTask(this.context);
    }

    if (this.locationCallback !== null && this.activeLocationInterval === intervalSec) {
      this.snapshot.powerTier = tier;
      this.snapshot.currentIntervalSeconds = intervalSec;
      this.notifyListeners();
      return '';
    }

    if (this.locationCallback !== null) {
      try {
        geoLocationManager.off('locationChange', this.locationCallback);
      } catch (_err) {
        // 忽略
      }
      this.locationCallback = null;
    }

    const request: geoLocationManager.ContinuousLocationRequest = {
      interval: intervalSec,
      locationScenario: geoLocationManager.PowerConsumptionScenario.LOW_POWER_CONSUMPTION
    };

    this.locationCallback = (location: geoLocationManager.Location): void => {
      this.handleLocationUpdate(location);
    };

    try {
      geoLocationManager.on('locationChange', request, this.locationCallback);
      this.activeLocationInterval = intervalSec;
      this.snapshot.powerTier = tier;
      this.snapshot.currentIntervalSeconds = intervalSec;
      this.notifyListeners();
      return '';
    } catch (error) {
      const err = error as BusinessError;
      this.locationCallback = null;
      this.activeLocationInterval = 0;
      const msg = `低功耗定位订阅失败 (${err.code}): ${err.message}`;
      this.appendLog(msg);
      return msg;
    }
  }

  private async stopLocationPolling(): Promise<void> {
    if (this.locationCallback !== null) {
      try {
        geoLocationManager.off('locationChange', this.locationCallback);
      } catch (error) {
        const err = error as BusinessError;
        hilog.warn(LOG_DOMAIN, LOG_TAG, 'off locationChange failed: %{public}d %{public}s', err.code, err.message);
      }
      this.locationCallback = null;
    }
    this.activeLocationInterval = 0;

    if (this.bgTaskActive && this.context !== null) {
      await this.stopContinuousBackgroundTask(this.context);
      this.bgTaskActive = false;
    }
  }

  private async startContinuousBackgroundTask(context: common.UIAbilityContext): Promise<void> {
    const wantAgentInfo: wantAgent.WantAgentInfo = {
      wants: [
        {
          bundleName: context.abilityInfo.bundleName,
          abilityName: context.abilityInfo.name
        }
      ],
      operationType: wantAgent.OperationType.START_ABILITY,
      requestCode: 0,
      wantAgentFlags: [wantAgent.WantAgentFlags.UPDATE_PRESENT_FLAG]
    };

    try {
      const agent: WantAgent = await wantAgent.getWantAgent(wantAgentInfo);
      await backgroundTaskManager.startBackgroundRunning(
        context,
        backgroundTaskManager.BackgroundMode.LOCATION,
        agent
      );
      this.bgTaskActive = true;
      hilog.info(LOG_DOMAIN, LOG_TAG, 'startBackgroundRunning LOCATION succeeded');
    } catch (error) {
      const err = error as BusinessError;
      this.appendLog(`后台长时任务申请异常 (${err.code}): ${err.message}`);
    }
  }

  private async stopContinuousBackgroundTask(context: common.UIAbilityContext): Promise<void> {
    try {
      await backgroundTaskManager.stopBackgroundRunning(context);
    } catch (_err) {
      // 忽略
    }
  }

  private evaluatePowerTier(distanceMeters: number): TierDecision {
    const baseInterval = Math.max(5, this.config.intervalSeconds);
    const travelThreshold = Math.max(35000, this.config.travelDistanceMeters);

    if (distanceMeters <= COMMUTE_MAX_DISTANCE_M) {
      this.farPeakDistanceMeters = 0;
      return { tier: 'COMMUTE', intervalSeconds: baseInterval };
    }

    if (distanceMeters <= MEDIUM_FAR_MAX_DISTANCE_M) {
      this.farPeakDistanceMeters = 0;
      return { tier: 'MEDIUM_FAR', intervalSeconds: MEDIUM_FAR_INTERVAL_SEC };
    }

    if (distanceMeters > this.farPeakDistanceMeters) {
      this.farPeakDistanceMeters = distanceMeters;
    }

    const dropMeters = this.farPeakDistanceMeters - distanceMeters;
    const isReturning = this.farPeakDistanceMeters > 0 &&
      dropMeters >= RETURN_DETECT_DELTA_M &&
      (dropMeters / this.farPeakDistanceMeters) >= RETURN_DETECT_RATIO;

    if (distanceMeters > travelThreshold) {
      if (isReturning) {
        return { tier: 'RETURNING', intervalSeconds: FAR_INTERVAL_SEC };
      }
      return { tier: 'TRAVEL', intervalSeconds: TRAVEL_INTERVAL_SEC };
    }

    if (isReturning) {
      return { tier: 'RETURNING', intervalSeconds: MEDIUM_FAR_INTERVAL_SEC };
    }
    return { tier: 'FAR', intervalSeconds: FAR_INTERVAL_SEC };
  }

  private handleLocationUpdate(location: geoLocationManager.Location): void {
    const distance = GeofenceMonitorService.haversineMeters(
      location.latitude,
      location.longitude,
      this.config.homeLatitude,
      this.config.homeLongitude
    );

    this.snapshot.lastLatitude = location.latitude;
    this.snapshot.lastLongitude = location.longitude;
    this.snapshot.lastDistanceMeters = Math.round(distance);
    this.snapshot.lastAccuracyMeters = Math.round(location.accuracy);
    this.snapshot.lastUpdateTime = this.nowClock();

    if (location.accuracy > MAX_ACCEPTABLE_ACCURACY_M) {
      this.appendLog(`忽略低精度漂移点: 距家 ${Math.round(distance)}m, 精度 ${Math.round(location.accuracy)}m`);
      this.notifyListeners();
      return;
    }

    const decision = this.evaluatePowerTier(distance);
    if (decision.intervalSeconds !== this.activeLocationInterval || decision.tier !== this.snapshot.powerTier) {
      const prevTier = this.snapshot.powerTier;
      this.startOrUpdateLocationPolling(decision.tier, decision.intervalSeconds).then(() => {
        if (prevTier !== decision.tier) {
          this.appendLog(
            `⚡ 省电档位切换: ${GeofenceMonitorService.tierDisplayName(decision.tier)} (${GeofenceMonitorService.formatInterval(decision.intervalSeconds)})`
          );
        }
      });
    }

    const leaveM = this.config.leaveRadiusMeters;
    const arriveM = this.config.arriveRadiusMeters;
    const currentZone = this.snapshot.zoneState;

    if (currentZone === 'UNKNOWN') {
      if (distance <= arriveM) {
        this.snapshot.zoneState = 'HOME';
        this.storage.saveZoneState('HOME');
        this.appendLog(`首次定位静默标定为「在家」(距家 ${Math.round(distance)}m)`);
      } else if (distance >= leaveM) {
        this.snapshot.zoneState = 'AWAY';
        this.storage.saveZoneState('AWAY');
        this.appendLog(`首次定位静默标定为「离家」(距家 ${Math.round(distance)}m)`);
      } else {
        this.appendLog(`首次定位处于缓冲带 (${Math.round(distance)}m)，等待明确区间标定`);
      }
      this.notifyListeners();
      return;
    }

    if (currentZone === 'HOME' && distance >= leaveM) {
      this.confirmAndTrigger('AWAY', 'leave_home', distance);
    } else if (currentZone === 'AWAY' && distance <= arriveM) {
      this.confirmAndTrigger('HOME', 'arrive_home', distance);
    } else {
      this.pendingTargetZone = 'UNKNOWN';
      this.pendingHitCount = 0;
    }

    this.notifyListeners();
  }

  private confirmAndTrigger(targetZone: ZoneState, action: GeofenceAction, distanceMeters: number): void {
    if (this.pendingTargetZone === targetZone) {
      this.pendingHitCount += 1;
    } else {
      this.pendingTargetZone = targetZone;
      this.pendingHitCount = 1;
    }

    if (this.pendingHitCount < CONSECUTIVE_CONFIRM_COUNT) {
      this.appendLog(
        `检测到进入 ${targetZone} 区间 (${Math.round(distanceMeters)}m)，防抖确认 ${this.pendingHitCount}/${CONSECUTIVE_CONFIRM_COUNT}`
      );
      return;
    }

    if (this.isSendingTrigger) {
      return;
    }

    this.isSendingTrigger = true;
    this.pendingTargetZone = 'UNKNOWN';
    this.pendingHitCount = 0;

    const actionText = action === 'leave_home' ? '上报离家' : '上报回家';
    this.appendLog(
      `🚀 「${this.config.memberName}」${actionText} (距家 ${Math.round(distanceMeters)}m)，正在通知飞书...`
    );

    FeishuWebhookService.sendGeofenceEvent(
      this.config.webhookUrl,
      this.config.memberName,
      action,
      distanceMeters,
      'geofence',
      false
    )
      .then((res: SendResult) => {
        if (res.ok) {
          this.snapshot.zoneState = targetZone;
          this.storage.saveZoneState(targetZone);
          this.snapshot.lastTriggerSummary =
            `${this.nowClock()} ✅ ${actionText} (${Math.round(distanceMeters)}m)`;
          this.storage.saveLastTriggerSummary(this.snapshot.lastTriggerSummary);
          this.appendLog(`✅ ${actionText}已送达飞书（由服务端按全员状态自动决策）`);
        } else {
          this.snapshot.lastTriggerSummary = `${this.nowClock()} ❌ ${actionText}发送失败: ${res.message}`;
          this.storage.saveLastTriggerSummary(this.snapshot.lastTriggerSummary);
          this.appendLog(`❌ ${actionText}发送失败: ${res.message}`);
        }
        this.notifyListeners();
      })
      .finally(() => {
        this.isSendingTrigger = false;
      });
  }

  private appendLog(message: string): void {
    const line = `[${this.nowClock()}] ${message}`;
    hilog.info(LOG_DOMAIN, LOG_TAG, '%{public}s', line);
    this.snapshot.logs.unshift(line);
    if (this.snapshot.logs.length > MAX_LOG_ITEMS) {
      this.snapshot.logs.length = MAX_LOG_ITEMS;
    }
  }

  private notifyListeners(): void {
    const copy = this.snapshot.clone();
    for (let i = 0; i < this.listeners.length; i++) {
      this.listeners[i](copy);
    }
  }

  private nowClock(): string {
    const d = new Date();
    const hh = String(d.getHours()).padStart(2, '0');
    const mm = String(d.getMinutes()).padStart(2, '0');
    const ss = String(d.getSeconds()).padStart(2, '0');
    return `${hh}:${mm}:${ss}`;
  }

  static modeDisplayName(mode: MonitorMode): string {
    return mode === 'HARDWARE_FENCE' ? '无感硬件围栏（零常驻通知）' : '实时距离省电（可看米数）';
  }

  static tierDisplayName(tier: PowerTier): string {
    if (tier === 'HARDWARE_SILENT') {
      return '🛰️ 无感硬件围栏守护中（零常驻通知 · 超省电）';
    }
    if (tier === 'WIFI_SILENT') {
      return '📶 家庭 Wi-Fi 静默（0 定位耗电 · 零通知）';
    }
    if (tier === 'COMMUTE') {
      return '🚗 通勤监测（低功耗融合定位）';
    }
    if (tier === 'MEDIUM_FAR') {
      return '🏢 中远距省电（8~30km）';
    }
    if (tier === 'FAR') {
      return '🛣️ 远距省电（30~100km）';
    }
    if (tier === 'TRAVEL') {
      return '✈️ 长途旅游休眠（>100km）';
    }
    if (tier === 'RETURNING') {
      return '🚀 返程加速监测中';
    }
    return '⏸️ 已暂停（0 耗电）';
  }

  static formatInterval(sec: number): string {
    if (sec <= 0) {
      return '静默';
    }
    if (sec >= 3600) {
      return `${Math.round(sec / 3600)}小时/次`;
    }
    if (sec >= 60) {
      return `${Math.round(sec / 60)}分钟/次`;
    }
    return `${sec}秒/次`;
  }

  static haversineMeters(lat1: number, lon1: number, lat2: number, lon2: number): number {
    const toRad = (deg: number): number => (deg * Math.PI) / 180.0;
    const dLat = toRad(lat2 - lat1);
    const dLon = toRad(lon2 - lon1);
    const a = Math.sin(dLat / 2) * Math.sin(dLat / 2) +
      Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) *
      Math.sin(dLon / 2) * Math.sin(dLon / 2);
    const c = 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
    return EARTH_RADIUS_METERS * c;
  }
}
