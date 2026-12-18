import { FenceExtensionAbility, geoLocationManager } from '@kit.LocationKit';
import { hilog } from '@kit.PerformanceAnalysisKit';
import { GeofenceAction, SendResult, ZoneState } from '../model/GeofenceModels';
import { FeishuWebhookService } from '../services/FeishuWebhookService';
import { StorageService } from '../services/StorageService';
import { WifiService } from '../services/WifiService';

const LOG_DOMAIN: number = 0x1024;
const LOG_TAG: string = 'RemoteLampFenceExt';

/**
 * HarmonyOS NEXT (API 14+) 后台硬件地理围栏按需唤醒扩展。
 *
 * 即使主进程在夜间待机时被系统回收，只要触发了已注册的 GNSS 硬件围栏，
 * 系统底层会自动拉起本 Extension 读取本地配置并向飞书 Webhook 上报，
 * 实现「零常驻通知栏提醒 + 进程被回收依然可靠触发」。
 */
export default class RemoteLampFenceExtension extends FenceExtensionAbility {
  onFenceStatusChange(
    transition: geoLocationManager.GeofenceTransition,
    _additions: Record<string, string>
  ): void {
    if (!transition) {
      return;
    }
    hilog.info(
      LOG_DOMAIN,
      LOG_TAG,
      'onFenceStatusChange id=%{public}d event=%{public}d',
      transition.geofenceId,
      transition.transitionEvent
    );
    this.handleTransitionAsync(transition);
  }

  onDestroy(): void {
    hilog.info(LOG_DOMAIN, LOG_TAG, 'RemoteLampFenceExtension onDestroy');
  }

  private async handleTransitionAsync(transition: geoLocationManager.GeofenceTransition): Promise<void> {
    const storage = new StorageService();
    storage.init(this.context);
    storage.reloadFromDisk();

    const cfg = storage.loadConfig();
    if (!cfg.monitoringEnabled || !cfg.hasValidWebhook()) {
      hilog.info(LOG_DOMAIN, LOG_TAG, 'Skip: monitoring disabled or webhook missing');
      return;
    }

    const savedIds = storage.loadFenceIds();
    let action: GeofenceAction | null = null;
    let targetZone: ZoneState = 'UNKNOWN';
    let reportDistance: number = 0;

    if (
      transition.geofenceId === savedIds.leaveFenceId &&
      transition.transitionEvent === geoLocationManager.GeofenceTransitionEvent.GEOFENCE_TRANSITION_EVENT_EXIT
    ) {
      action = 'leave_home';
      targetZone = 'AWAY';
      reportDistance = cfg.leaveRadiusMeters;
    } else if (
      transition.geofenceId === savedIds.arriveFenceId &&
      transition.transitionEvent === geoLocationManager.GeofenceTransitionEvent.GEOFENCE_TRANSITION_EVENT_ENTER
    ) {
      action = 'arrive_home';
      targetZone = 'HOME';
      reportDistance = cfg.arriveRadiusMeters;
    } else if (
      transition.transitionEvent === geoLocationManager.GeofenceTransitionEvent.GEOFENCE_TRANSITION_EVENT_EXIT
    ) {
      action = 'leave_home';
      targetZone = 'AWAY';
      reportDistance = cfg.leaveRadiusMeters;
    } else if (
      transition.transitionEvent === geoLocationManager.GeofenceTransitionEvent.GEOFENCE_TRANSITION_EVENT_ENTER
    ) {
      action = 'arrive_home';
      targetZone = 'HOME';
      reportDistance = cfg.arriveRadiusMeters;
    }

    if (action === null) {
      return;
    }

    // 硬件围栏本身是边沿触发，绝不因本地旧 zoneState 拦截真实跨越事件（防止漏报一次回家后永久死锁离家）；
    // 仅保留 15 秒跨进程去重，由 Ubuntu 服务端结合实时 Wi-Fi 统一裁决。
    const dispatchKey = `${cfg.memberName}:${action}`;
    if (storage.isRecentlyDispatched(dispatchKey, 15000)) {
      hilog.info(LOG_DOMAIN, LOG_TAG, 'Skip recently dispatched %{public}s', dispatchKey);
      return;
    }

    // 家庭 Wi-Fi 漂移拦截与 IP 获取
    let lanIp = '';
    if (cfg.homeWifiSsids.trim().length > 0) {
      const ssid = await WifiService.getCurrentSsid();
      const onHomeWifi = WifiService.matchesHomeWifi(ssid, cfg.homeWifiSsids);
      if (action === 'leave_home' && onHomeWifi) {
        hilog.info(LOG_DOMAIN, LOG_TAG, 'Blocked leave_home drift while connected to home Wi-Fi %{public}s', ssid);
        return;
      }
      if (action === 'arrive_home' && onHomeWifi) {
        lanIp = WifiService.getCurrentIpv4();
      }
    }

    storage.markDispatched(dispatchKey);
    const res: SendResult = await FeishuWebhookService.sendGeofenceEvent(
      cfg.webhookUrl,
      cfg.memberName,
      action,
      reportDistance,
      'gnss_fence',
      false,
      lanIp
    );

    const d = new Date();
    const clock = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(d.getSeconds()).padStart(2, '0')}`;
    const label = action === 'leave_home' ? '后台围栏离家' : '后台围栏回家';
    if (res.ok) {
      storage.saveZoneState(targetZone);
      if (lanIp.length > 0) {
        storage.saveLastReportedLanIp(lanIp);
      }
      storage.saveLastTriggerSummary(`${clock} ✅ ${label} (Extension拉起)`);
      hilog.info(LOG_DOMAIN, LOG_TAG, 'Dispatched %{public}s via Extension OK', action);
    } else {
      storage.saveLastTriggerSummary(`${clock} ❌ ${label}失败: ${res.message}`);
      hilog.error(LOG_DOMAIN, LOG_TAG, 'Dispatched %{public}s via Extension failed: %{public}s', action, res.message);
    }
  }
}
