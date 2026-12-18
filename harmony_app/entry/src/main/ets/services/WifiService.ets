import { BusinessError } from '@kit.BasicServicesKit';
import { wifiManager } from '@kit.ConnectivityKit';

export type WifiChangeCallback = (connected: boolean, ssid: string) => void;

/**
 * 家庭 Wi-Fi 检测与连接变化监听服务。
 * 连上家里 Wi-Fi 时触发零定位静默模式；断开或切换至外部网络时唤醒低功耗围栏轮询。
 */
export class WifiService {
  private nativeCallback: ((state: number) => void) | null = null;

  static normalizeSsid(raw: string): string {
    const trimmed = raw.trim();
    if (trimmed.length >= 2 && trimmed.startsWith('"') && trimmed.endsWith('"')) {
      return trimmed.substring(1, trimmed.length - 1).trim();
    }
    return trimmed;
  }

  static async getCurrentSsid(): Promise<string> {
    try {
      if (!wifiManager.isWifiActive() || !wifiManager.isConnected()) {
        return '';
      }
      const info: wifiManager.WifiLinkedInfo = await wifiManager.getLinkedInfo();
      const ssid = WifiService.normalizeSsid(info.ssid || '');
      if (ssid === '<unknown ssid>') {
        return '';
      }
      return ssid;
    } catch (_err) {
      return '';
    }
  }

  /**
   * 获取当前已连 Wi-Fi 的 IPv4 地址（大端无符号 32 位整数转点分十进制），供服务端自动学习追踪、免配静态 IP。
   */
  static getCurrentIpv4(): string {
    try {
      if (!wifiManager.isWifiActive() || !wifiManager.isConnected()) {
        return '';
      }
      const ipInfo: wifiManager.IpInfo = wifiManager.getIpInfo();
      const ipNum: number = ipInfo.ipAddress;
      if (!ipNum || ipNum === 0) {
        return '';
      }
      const b1 = (ipNum >>> 24) & 0xFF;
      const b2 = (ipNum >>> 16) & 0xFF;
      const b3 = (ipNum >>> 8) & 0xFF;
      const b4 = ipNum & 0xFF;
      if (b1 === 0 || b1 === 127) {
        return '';
      }
      return `${b1}.${b2}.${b3}.${b4}`;
    } catch (_err) {
      return '';
    }
  }

  /**
   * 支持在输入框里用英文逗号、中文逗号或顿号配置多个家里 Wi-Fi（如 2.4G 与 5G）。
   */
  static matchesHomeWifi(currentSsid: string, configuredSsids: string): boolean {
    const curr = WifiService.normalizeSsid(currentSsid);
    if (!curr || !configuredSsids.trim()) {
      return false;
    }
    const parts = configuredSsids.split(/[,，、;；]+/);
    for (let i = 0; i < parts.length; i++) {
      const candidate = WifiService.normalizeSsid(parts[i]);
      if (candidate.length > 0 && candidate === curr) {
        return true;
      }
    }
    return false;
  }

  subscribe(callback: WifiChangeCallback): void {
    this.unsubscribe();
    this.nativeCallback = (state: number): void => {
      if (state === 1) {
        WifiService.getCurrentSsid().then((ssid: string) => {
          callback(true, ssid);
        });
      } else {
        callback(false, '');
      }
    };
    try {
      wifiManager.on('wifiConnectionChange', this.nativeCallback);
    } catch (error) {
      const err = error as BusinessError;
      console.error(`wifiConnectionChange subscribe failed: ${err.code} ${err.message}`);
      this.nativeCallback = null;
    }
  }

  unsubscribe(): void {
    if (this.nativeCallback !== null) {
      try {
        wifiManager.off('wifiConnectionChange', this.nativeCallback);
      } catch (_err) {
        // 忽略解绑异常
      }
      this.nativeCallback = null;
    }
  }
}
