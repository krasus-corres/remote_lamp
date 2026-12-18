import { abilityAccessCtrl, bundleManager, common, Permissions, Want } from '@kit.AbilityKit';
import { BusinessError } from '@kit.BasicServicesKit';

export interface PermissionStatus {
  foregroundGranted: boolean;
  backgroundGranted: boolean;
}

const FOREGROUND_PERMISSIONS: Array<Permissions> = [
  'ohos.permission.APPROXIMATELY_LOCATION',
  'ohos.permission.LOCATION'
];

const BACKGROUND_PERMISSION: Permissions = 'ohos.permission.LOCATION_IN_BACKGROUND';

/**
 * 定位与后台定位权限检查及引导服务。
 */
export class PermissionService {
  private static getTokenId(): number {
    const bundleInfo = bundleManager.getBundleInfoForSelfSync(
      bundleManager.BundleFlag.GET_BUNDLE_INFO_WITH_APPLICATION
    );
    return bundleInfo.appInfo.accessTokenId;
  }

  static checkStatus(): PermissionStatus {
    const atManager = abilityAccessCtrl.createAtManager();
    let tokenId: number = 0;
    try {
      tokenId = PermissionService.getTokenId();
    } catch (_err) {
      return { foregroundGranted: false, backgroundGranted: false };
    }

    const approx = atManager.checkAccessTokenSync(tokenId, 'ohos.permission.APPROXIMATELY_LOCATION');
    const exact = atManager.checkAccessTokenSync(tokenId, 'ohos.permission.LOCATION');
    const bg = atManager.checkAccessTokenSync(tokenId, BACKGROUND_PERMISSION);

    return {
      foregroundGranted: approx === abilityAccessCtrl.GrantStatus.PERMISSION_GRANTED &&
        exact === abilityAccessCtrl.GrantStatus.PERMISSION_GRANTED,
      backgroundGranted: bg === abilityAccessCtrl.GrantStatus.PERMISSION_GRANTED
    };
  }

  /**
   * 申请前台精准定位与模糊定位权限。
   */
  static async requestForegroundLocation(context: common.UIAbilityContext): Promise<boolean> {
    const atManager = abilityAccessCtrl.createAtManager();
    try {
      const result = await atManager.requestPermissionsFromUser(context, FOREGROUND_PERMISSIONS);
      if (result.authResults.length < FOREGROUND_PERMISSIONS.length) {
        return false;
      }
      for (let i = 0; i < result.authResults.length; i++) {
        if (result.authResults[i] !== abilityAccessCtrl.GrantStatus.PERMISSION_GRANTED) {
          return false;
        }
      }
      return true;
    } catch (_err) {
      return false;
    }
  }

  /**
   * HarmonyOS NEXT 要求后台定位权限由用户手动在系统设置弹窗中勾选「始终允许」。
   * 优先拉起系统原生权限二次设置半模态窗口，失败时降级跳转系统应用详情页。
   */
  static async openBackgroundLocationSetting(context: common.UIAbilityContext): Promise<boolean> {
    const atManager = abilityAccessCtrl.createAtManager();
    try {
      const results = await atManager.requestPermissionOnSetting(context, [BACKGROUND_PERMISSION]);
      return results.length > 0 && results[0] === abilityAccessCtrl.GrantStatus.PERMISSION_GRANTED;
    } catch (_err) {
      // 降级：跳转至系统设置中本应用的权限管理页
      try {
        const want: Want = {
          bundleName: 'com.huawei.hmos.settings',
          abilityName: 'com.huawei.hmos.settings.MainAbility',
          uri: 'application_info_entry',
          parameters: {
            pushParams: context.abilityInfo.bundleName
          }
        };
        await context.startAbility(want);
      } catch (startErr) {
        const err = startErr as BusinessError;
        console.error(`open settings failed: ${err.code} ${err.message}`);
      }
      return PermissionService.checkStatus().backgroundGranted;
    }
  }
}
