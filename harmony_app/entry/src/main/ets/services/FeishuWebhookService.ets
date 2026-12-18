import { http } from '@kit.NetworkKit';
import { BusinessError } from '@kit.BasicServicesKit';
import {
  FeishuWebhookBody,
  FeishuWebhookResponse,
  GeofenceAction,
  GeofenceEventPayload,
  SendResult
} from '../model/GeofenceModels';

/**
 * 飞书自定义机器人 Webhook 触发客户端（内置切网失败延迟重试）。
 */
export class FeishuWebhookService {
  private static delay(ms: number): Promise<void> {
    return new Promise<void>((resolve) => {
      setTimeout(() => {
        resolve();
      }, ms);
    });
  }

  static async sendGeofenceEvent(
    webhookUrl: string,
    memberName: string,
    action: GeofenceAction,
    distanceMeters: number,
    source: string = 'geofence',
    force: boolean = false,
    lanIp: string = ''
  ): Promise<SendResult> {
    const cleanUser = memberName.trim() || '我';
    const cleanIp = lanIp.trim();
    const payload: GeofenceEventPayload = {
      event: 'geofence',
      user: cleanUser,
      action: action,
      distance_m: Math.round(distanceMeters),
      source: source
    };
    if (force) {
      payload.force = true;
    }
    if (cleanIp.length > 0) {
      payload.lan_ip = cleanIp;
    }
    return FeishuWebhookService.sendTextCommandWithRetry(webhookUrl, JSON.stringify(payload), 2, 2000);
  }

  static async sendTextCommandWithRetry(
    webhookUrl: string,
    text: string,
    maxAttempts: number = 2,
    retryDelayMs: number = 2000
  ): Promise<SendResult> {
    let lastResult: SendResult = { ok: false, message: '未发送' };
    for (let attempt = 1; attempt <= maxAttempts; attempt++) {
      lastResult = await FeishuWebhookService.sendTextCommand(webhookUrl, text);
      if (lastResult.ok) {
        return lastResult;
      }
      if (attempt < maxAttempts) {
        await FeishuWebhookService.delay(retryDelayMs);
      }
    }
    return lastResult;
  }

  static async sendTextCommand(webhookUrl: string, text: string): Promise<SendResult> {
    const url = webhookUrl.trim();
    if (!url) {
      return { ok: false, message: '未填写飞书 Webhook 地址' };
    }

    const body: FeishuWebhookBody = {
      msg_type: 'text',
      content: { text: text }
    };

    const httpRequest = http.createHttp();
    try {
      const response = await httpRequest.request(url, {
        method: http.RequestMethod.POST,
        header: {
          'Content-Type': 'application/json'
        },
        extraData: JSON.stringify(body),
        connectTimeout: 10000,
        readTimeout: 10000
      });

      const statusCode = response.responseCode;
      if (statusCode !== http.ResponseCode.OK) {
        return { ok: false, message: `HTTP ${statusCode}` };
      }

      const rawStr = typeof response.result === 'string' ? response.result : String(response.result);
      try {
        const parsed = JSON.parse(rawStr) as FeishuWebhookResponse;
        const feishuCode = parsed.code !== undefined ? parsed.code : parsed.StatusCode;
        if (feishuCode === 0) {
          return { ok: true, message: '飞书已接收（约 3 秒内自动判定执行）' };
        }
        const errMsg = parsed.msg ?? parsed.StatusMessage ?? '未知错误';
        return { ok: false, message: `飞书返回异常 code=${feishuCode}: ${errMsg}` };
      } catch (_parseErr) {
        return { ok: true, message: 'HTTP 200 已发送' };
      }
    } catch (error) {
      const err = error as BusinessError;
      return { ok: false, message: `网络异常 (${err.code}): ${err.message}` };
    } finally {
      httpRequest.destroy();
    }
  }
}
