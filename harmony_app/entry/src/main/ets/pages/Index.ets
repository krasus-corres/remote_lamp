import { promptAction } from '@kit.ArkUI';
import { BusinessError } from '@kit.BasicServicesKit';
import { GeofenceConfig, MonitorMode, MonitorSnapshot, PowerTier, ZoneState } from '../model/GeofenceModels';
import { GeofenceMonitorService, SnapshotListener } from '../services/GeofenceMonitorService';
import { PermissionService } from '../services/PermissionService';
import { WifiService } from '../services/WifiService';

const APP_VERSION: string = 'v2.2.0';

@Entry
@Component
struct Index {
  private monitor: GeofenceMonitorService = GeofenceMonitorService.getInstance();
  private listener: SnapshotListener | null = null;

  @State snapshot: MonitorSnapshot = new MonitorSnapshot();
  @State selectedMode: MonitorMode = 'HARDWARE_FENCE';
  @State memberNameInput: string = '我';
  @State webhookInput: string = '';
  @State homeWifiInput: string = '';
  @State latInput: string = '';
  @State lngInput: string = '';
  @State leaveRadiusInput: string = '1500';
  @State arriveRadiusInput: string = '100';
  @State travelKmInput: string = '100';
  @State intervalInput: string = '20';
  @State isBusy: boolean = false;

  aboutToAppear(): void {
    const cfg = this.monitor.getConfig();
    this.selectedMode = cfg.monitorMode;
    this.memberNameInput = cfg.memberName || '我';
    this.webhookInput = cfg.webhookUrl;
    this.homeWifiInput = cfg.homeWifiSsids;
    this.latInput = cfg.homeLatitude !== 0 ? cfg.homeLatitude.toFixed(6) : '';
    this.lngInput = cfg.homeLongitude !== 0 ? cfg.homeLongitude.toFixed(6) : '';
    this.leaveRadiusInput = String(cfg.leaveRadiusMeters);
    this.arriveRadiusInput = String(cfg.arriveRadiusMeters);
    this.travelKmInput = String(Math.round(cfg.travelDistanceMeters / 1000));
    this.intervalInput = String(cfg.intervalSeconds);

    this.listener = (snap: MonitorSnapshot): void => {
      this.snapshot = snap;
      this.selectedMode = snap.monitorMode;
    };
    this.monitor.subscribe(this.listener);
    this.monitor.refreshPermissionStatus();
    this.monitor.refreshWifiSnapshot();
  }

  aboutToDisappear(): void {
    if (this.listener !== null) {
      this.monitor.unsubscribe(this.listener);
      this.listener = null;
    }
  }

  private showToast(msg: string): void {
    try {
      promptAction.showToast({ message: msg, duration: 2400 });
    } catch (_err) {
      // 忽略异常
    }
  }

  private zoneLabel(state: ZoneState): string {
    if (state === 'HOME') {
      return '在家 (HOME)';
    }
    if (state === 'AWAY') {
      return '离家 (AWAY)';
    }
    return '待定位标定';
  }

  private zoneColor(state: ZoneState): string {
    if (state === 'HOME') {
      return '#16A34A';
    }
    if (state === 'AWAY') {
      return '#EA580C';
    }
    return '#64748B';
  }

  private tierBgColor(tier: PowerTier): string {
    if (tier === 'WIFI_SILENT' || tier === 'HARDWARE_SILENT') {
      return '#DCFCE7';
    }
    if (tier === 'TRAVEL') {
      return '#E0E7FF';
    }
    if (tier === 'RETURNING') {
      return '#FEF3C7';
    }
    if (tier === 'STOPPED') {
      return '#F1F5F9';
    }
    return '#EFF6FF';
  }

  private tierTextColor(tier: PowerTier): string {
    if (tier === 'WIFI_SILENT' || tier === 'HARDWARE_SILENT') {
      return '#166534';
    }
    if (tier === 'TRAVEL') {
      return '#3730A3';
    }
    if (tier === 'RETURNING') {
      return '#92400E';
    }
    if (tier === 'STOPPED') {
      return '#475569';
    }
    return '#1E40AF';
  }

  private formatDistance(meters: number): string {
    if (meters < 0) {
      return this.selectedMode === 'HARDWARE_FENCE' ? '硬件托管中' : '--';
    }
    if (meters === 0 && this.snapshot.onHomeWifi) {
      return '0 m (家庭Wi-Fi)';
    }
    if (meters >= 1000) {
      return `${(meters / 1000).toFixed(2)} km (${meters} m)`;
    }
    return `${meters} m`;
  }

  private saveFormConfig(): boolean {
    const cfg = new GeofenceConfig();
    cfg.memberName = this.memberNameInput.trim() || '我';
    cfg.monitorMode = this.selectedMode;
    cfg.webhookUrl = this.webhookInput.trim();
    cfg.homeWifiSsids = this.homeWifiInput.trim();
    cfg.homeLatitude = Number(this.latInput.trim()) || 0;
    cfg.homeLongitude = Number(this.lngInput.trim()) || 0;
    cfg.leaveRadiusMeters = Number(this.leaveRadiusInput.trim()) || 1500;
    cfg.arriveRadiusMeters = Number(this.arriveRadiusInput.trim()) || 100;
    const travelKm = Number(this.travelKmInput.trim()) || 100;
    cfg.travelDistanceMeters = Math.round(travelKm * 1000);
    cfg.intervalSeconds = Number(this.intervalInput.trim()) || 20;

    const err = this.monitor.updateConfig(cfg);
    if (err) {
      this.showToast(err);
      return false;
    }
    this.showToast('配置已保存');
    return true;
  }

  private async handleSwitchMode(mode: MonitorMode): Promise<void> {
    if (this.isBusy || this.selectedMode === mode) {
      return;
    }
    this.isBusy = true;
    try {
      this.selectedMode = mode;
      const err = await this.monitor.switchMonitorMode(mode);
      if (err) {
        this.showToast(err);
      } else {
        this.showToast(`已切换为：${GeofenceMonitorService.modeDisplayName(mode)}`);
      }
    } finally {
      this.isBusy = false;
    }
  }

  private async handleToggleMonitor(): Promise<void> {
    if (this.isBusy) {
      return;
    }
    this.isBusy = true;
    try {
      if (this.snapshot.isRunning) {
        await this.monitor.stopMonitoring();
        this.showToast('已暂停监控（0 耗电模式）');
      } else {
        if (!this.saveFormConfig()) {
          return;
        }
        const err = await this.monitor.startMonitoring();
        if (err) {
          this.showToast(err);
        } else {
          this.showToast(
            this.selectedMode === 'HARDWARE_FENCE'
              ? '无感硬件围栏已开启（零常驻通知）'
              : '实时距离省电监控已开启'
          );
        }
      }
    } finally {
      this.isBusy = false;
    }
  }

  private async handleSetHomeHere(): Promise<void> {
    if (this.isBusy) {
      return;
    }
    this.isBusy = true;
    try {
      const loc = await this.monitor.fetchCurrentLocationOnce();
      this.latInput = loc.latitude.toFixed(6);
      this.lngInput = loc.longitude.toFixed(6);
      this.saveFormConfig();
      this.showToast('已将当前位置设为家庭坐标');
    } catch (error) {
      const err = error as BusinessError;
      this.showToast(err.message || '获取定位失败，请检查定位权限和开关');
    } finally {
      this.isBusy = false;
    }
  }

  private async handleUseCurrentWifi(): Promise<void> {
    const ssid = await WifiService.getCurrentSsid();
    if (!ssid) {
      this.showToast('当前未连接 Wi-Fi（或未授予位置权限），请先连上家里 Wi-Fi');
      return;
    }
    if (!this.homeWifiInput.trim()) {
      this.homeWifiInput = ssid;
    } else if (!WifiService.matchesHomeWifi(ssid, this.homeWifiInput)) {
      this.homeWifiInput = `${this.homeWifiInput.trim()},${ssid}`;
    }
    this.saveFormConfig();
    this.showToast(`已添加家庭 Wi-Fi：${ssid}`);
  }

  private async handleRequestForegroundPerm(): Promise<void> {
    const ctx = this.monitor.getContext();
    if (ctx === null) {
      return;
    }
    const ok = await PermissionService.requestForegroundLocation(ctx);
    this.monitor.refreshPermissionStatus();
    this.showToast(ok ? '已获得精准定位权限' : '定位权限未授予');
  }

  private async handleOpenBackgroundPerm(): Promise<void> {
    const ctx = this.monitor.getContext();
    if (ctx === null) {
      return;
    }
    const ok = await PermissionService.openBackgroundLocationSetting(ctx);
    this.monitor.refreshPermissionStatus();
    if (ok) {
      this.showToast('已获得「始终允许」后台定位权限');
    }
  }

  build() {
    Scroll() {
      Column({ space: 14 }) {
        // 顶部标题栏
        Row() {
          Column({ space: 2 }) {
            Row({ space: 8 }) {
              Text('人车家 · 地理围栏控灯')
                .fontSize(22)
                .fontWeight(FontWeight.Bold)
                .fontColor('#0F172A')
              Text(APP_VERSION)
                .fontSize(11)
                .fontWeight(FontWeight.Medium)
                .fontColor('#1D4ED8')
                .backgroundColor('#EFF6FF')
                .padding({ left: 7, right: 7, top: 2, bottom: 2 })
                .borderRadius(8)
            }
            .alignItems(VerticalAlign.Center)
            Text('无感硬件围栏（API 14 防杀唤醒）· 家庭 Wi-Fi 自动 IP 协同')
              .fontSize(12)
              .fontColor('#64748B')
          }
          .alignItems(HorizontalAlign.Start)
        }
        .width('100%')
        .padding({ top: 6, bottom: 2 })

        // 0. 双模式一键切换卡片
        Column({ space: 8 }) {
          Row() {
            Text('运行模式选择（可随时切换）')
              .fontSize(14)
              .fontWeight(FontWeight.Bold)
              .fontColor('#0F172A')
            Blank()
            Text(this.snapshot.hardwareFenceSupported ? '硬件围栏可用' : '仅支持实时模式')
              .fontSize(11)
              .fontColor(this.snapshot.hardwareFenceSupported ? '#16A34A' : '#D97706')
          }
          .width('100%')

          Row({ space: 8 }) {
            Button('🛰️ 无感硬件围栏\n(零常驻通知)')
              .layoutWeight(1)
              .height(48)
              .fontSize(12)
              .fontWeight(this.selectedMode === 'HARDWARE_FENCE' ? FontWeight.Bold : FontWeight.Normal)
              .backgroundColor(this.selectedMode === 'HARDWARE_FENCE' ? '#16A34A' : '#F1F5F9')
              .fontColor(this.selectedMode === 'HARDWARE_FENCE' ? '#FFFFFF' : '#334155')
              .borderRadius(10)
              .enabled(!this.isBusy)
              .onClick(() => {
                this.handleSwitchMode('HARDWARE_FENCE');
              })

            Button('📡 实时距离省电\n(可看米数/长时保活)')
              .layoutWeight(1)
              .height(48)
              .fontSize(12)
              .fontWeight(this.selectedMode === 'CONTINUOUS_POWER_SAVE' ? FontWeight.Bold : FontWeight.Normal)
              .backgroundColor(this.selectedMode === 'CONTINUOUS_POWER_SAVE' ? '#2563EB' : '#F1F5F9')
              .fontColor(this.selectedMode === 'CONTINUOUS_POWER_SAVE' ? '#FFFFFF' : '#334155')
              .borderRadius(10)
              .enabled(!this.isBusy)
              .onClick(() => {
                this.handleSwitchMode('CONTINUOUS_POWER_SAVE');
              })
          }
          .width('100%')

          Text(
            this.selectedMode === 'HARDWARE_FENCE'
              ? '✨ 推荐日常使用：由硬件 GNSS 芯片托管离家/回家双围栏 + API 14 后台 Extension 防杀唤醒，通知栏完全无常驻提醒。'
              : '🔧 适合首次调试或室内弱卫星场景：在家连 Wi-Fi 零定位零通知；离家后低功耗融合定位并按距离 20s~6h 自动降频。'
          )
            .fontSize(11)
            .fontColor('#64748B')
            .width('100%')
        }
        .width('100%')
        .padding(14)
        .backgroundColor('#FFFFFF')
        .borderRadius(14)

        // 1. 实时状态与省电档位总览卡片
        Column({ space: 10 }) {
          Row() {
            Text(this.snapshot.isRunning ? `● 监控中 (${this.memberNameInput || '我'})` : '○ 监控已暂停（0 耗电）')
              .fontSize(15)
              .fontWeight(FontWeight.Bold)
              .fontColor(this.snapshot.isRunning ? '#16A34A' : '#64748B')

            Blank()

            Text(this.zoneLabel(this.snapshot.zoneState))
              .fontSize(13)
              .fontWeight(FontWeight.Medium)
              .fontColor('#FFFFFF')
              .backgroundColor(this.zoneColor(this.snapshot.zoneState))
              .padding({ left: 10, right: 10, top: 4, bottom: 4 })
              .borderRadius(12)
          }
          .width('100%')

          Row() {
            Text(
              `${GeofenceMonitorService.tierDisplayName(this.snapshot.powerTier)}` +
                (this.snapshot.currentIntervalSeconds > 0
                  ? ` · ${GeofenceMonitorService.formatInterval(this.snapshot.currentIntervalSeconds)}`
                  : '')
            )
              .fontSize(12)
              .fontWeight(FontWeight.Medium)
              .fontColor(this.tierTextColor(this.snapshot.powerTier))
          }
          .width('100%')
          .padding({ left: 10, right: 10, top: 7, bottom: 7 })
          .backgroundColor(this.tierBgColor(this.snapshot.powerTier))
          .borderRadius(8)

          if (this.selectedMode === 'HARDWARE_FENCE' && this.snapshot.isRunning) {
            Text(
              `硬件围栏状态：离家圈(${this.leaveRadiusInput}m) ID=${this.snapshot.leaveFenceId} · 回家圈(${this.arriveRadiusInput}m) ID=${this.snapshot.arriveFenceId}`
            )
              .fontSize(11)
              .fontColor('#166534')
              .width('100%')
          }

          Row() {
            Column({ space: 4 }) {
              Text('距家状态 / 距离')
                .fontSize(12)
                .fontColor('#64748B')
              Text(this.formatDistance(this.snapshot.lastDistanceMeters))
                .fontSize(19)
                .fontWeight(FontWeight.Bold)
                .fontColor('#0F172A')
            }
            .alignItems(HorizontalAlign.Start)

            Blank()

            Column({ space: 4 }) {
              Text('当前 Wi-Fi / 更新时间')
                .fontSize(12)
                .fontColor('#64748B')
              Text(
                `${this.snapshot.currentWifiSsid || '蜂窝/无Wi-Fi'} · ${this.snapshot.lastUpdateTime}`
              )
                .fontSize(12)
                .fontColor('#334155')
            }
            .alignItems(HorizontalAlign.End)
          }
          .width('100%')

          Text(`上次上报：${this.snapshot.lastTriggerSummary}`)
            .fontSize(12)
            .fontColor('#475569')
            .width('100%')

          Button(
            this.snapshot.isRunning
              ? '⏸️ 暂停监控（外出旅游可一键彻底省电）'
              : (this.selectedMode === 'HARDWARE_FENCE' ? '▶️ 开启无感硬件围栏（零常驻通知）' : '▶️ 开启实时距离省电监控')
          )
            .width('100%')
            .height(44)
            .fontSize(14)
            .fontWeight(FontWeight.Medium)
            .backgroundColor(this.snapshot.isRunning ? '#DC2626' : '#2563EB')
            .fontColor('#FFFFFF')
            .borderRadius(10)
            .enabled(!this.isBusy)
            .onClick(() => {
              this.handleToggleMonitor();
            })

          Row({ space: 8 }) {
            Button('标记本机在家')
              .layoutWeight(1)
              .height(34)
              .fontSize(12)
              .backgroundColor('#F1F5F9')
              .fontColor('#334155')
              .onClick(() => {
                this.monitor.resetZoneState('HOME');
                this.showToast('本机状态已标定为「在家」');
              })
            Button('标记本机离家')
              .layoutWeight(1)
              .height(34)
              .fontSize(12)
              .backgroundColor('#F1F5F9')
              .fontColor('#334155')
              .onClick(() => {
                this.monitor.resetZoneState('AWAY');
                this.showToast('本机状态已标定为「离家」');
              })
          }
          .width('100%')
        }
        .width('100%')
        .padding(16)
        .backgroundColor('#FFFFFF')
        .borderRadius(14)

        // 2. 定位权限状态卡片
        Column({ space: 8 }) {
          Text('定位权限自检')
            .fontSize(15)
            .fontWeight(FontWeight.Bold)
            .fontColor('#0F172A')
            .width('100%')

          Row() {
            Text(`前台精准定位：${this.snapshot.foregroundPermGranted ? '✅ 已授权' : '⚠️ 未授权'}`)
              .fontSize(13)
              .fontColor(this.snapshot.foregroundPermGranted ? '#16A34A' : '#D97706')
            Blank()
            if (!this.snapshot.foregroundPermGranted) {
              Button('申请权限')
                .height(30)
                .fontSize(12)
                .onClick(() => {
                  this.handleRequestForegroundPerm();
                })
            }
          }
          .width('100%')

          Row() {
            Text(`后台「始终允许」：${this.snapshot.backgroundPermGranted ? '✅ 已授权' : '⚠️ 建议开启'}`)
              .fontSize(13)
              .fontColor(this.snapshot.backgroundPermGranted ? '#16A34A' : '#D97706')
            Blank()
            Button(this.snapshot.backgroundPermGranted ? '重新检查' : '去设置开启')
              .height(30)
              .fontSize(12)
              .backgroundColor(this.snapshot.backgroundPermGranted ? '#E2E8F0' : '#2563EB')
              .fontColor(this.snapshot.backgroundPermGranted ? '#334155' : '#FFFFFF')
              .onClick(() => {
                this.handleOpenBackgroundPerm();
              })
          }
          .width('100%')
        }
        .width('100%')
        .padding(16)
        .backgroundColor('#FFFFFF')
        .borderRadius(14)

        // 3. 成员、家庭 Wi-Fi 与围栏参数配置卡片
        Column({ space: 10 }) {
          Text('成员、家庭 Wi-Fi 与围栏参数')
            .fontSize(15)
            .fontWeight(FontWeight.Bold)
            .fontColor('#0F172A')
            .width('100%')

          Text('本机成员名称（需与服务端 devices.yaml 中 household.members 一致）')
            .fontSize(12)
            .fontColor('#475569')
            .width('100%')

          TextInput({ placeholder: '例如：我 / 老婆', text: this.memberNameInput })
            .width('100%')
            .height(40)
            .backgroundColor('#F8FAFC')
            .borderRadius(8)
            .onChange((val: string) => {
              this.memberNameInput = val;
            })

          Text('家庭 Wi-Fi 名称（支持逗号填多个，如 5G 与 2.4G；连上即 0 定位耗电）')
            .fontSize(12)
            .fontColor('#475569')
            .width('100%')

          Row({ space: 8 }) {
            TextInput({ placeholder: '如 Home_5G,Home_2.4G', text: this.homeWifiInput })
              .layoutWeight(1)
              .height(40)
              .backgroundColor('#F8FAFC')
              .borderRadius(8)
              .onChange((val: string) => {
                this.homeWifiInput = val;
              })

            Button('📶 读取当前')
              .height(40)
              .fontSize(12)
              .backgroundColor('#ECFDF5')
              .fontColor('#047857')
              .borderRadius(8)
              .onClick(() => {
                this.handleUseCurrentWifi();
              })
          }
          .width('100%')

          Text('飞书自定义机器人 Webhook 地址（仅保存在本机）')
            .fontSize(12)
            .fontColor('#475569')
            .width('100%')

          TextInput({
            placeholder: 'https://open.feishu.cn/open-apis/bot/v2/hook/...',
            text: this.webhookInput
          })
            .type(InputType.Password)
            .width('100%')
            .height(40)
            .backgroundColor('#F8FAFC')
            .borderRadius(8)
            .onChange((val: string) => {
              this.webhookInput = val;
            })

          Row({ space: 8 }) {
            Column({ space: 4 }) {
              Text('家庭纬度 (Lat)')
                .fontSize(12)
                .fontColor('#475569')
              TextInput({ placeholder: '如 31.230416', text: this.latInput })
                .width('100%')
                .height(38)
                .backgroundColor('#F8FAFC')
                .borderRadius(8)
                .onChange((val: string) => {
                  this.latInput = val;
                })
            }
            .layoutWeight(1)
            .alignItems(HorizontalAlign.Start)

            Column({ space: 4 }) {
              Text('家庭经度 (Lng)')
                .fontSize(12)
                .fontColor('#475569')
              TextInput({ placeholder: '如 121.473701', text: this.lngInput })
                .width('100%')
                .height(38)
                .backgroundColor('#F8FAFC')
                .borderRadius(8)
                .onChange((val: string) => {
                  this.lngInput = val;
                })
            }
            .layoutWeight(1)
            .alignItems(HorizontalAlign.Start)
          }
          .width('100%')

          Button('📍 一键将当前位置设为家庭坐标')
            .width('100%')
            .height(38)
            .fontSize(13)
            .backgroundColor('#EFF6FF')
            .fontColor('#1D4ED8')
            .borderRadius(8)
            .enabled(!this.isBusy)
            .onClick(() => {
              this.handleSetHomeHere();
            })

          Row({ space: 8 }) {
            Column({ space: 4 }) {
              Text('离家 (>米)')
                .fontSize(11)
                .fontColor('#475569')
              TextInput({ text: this.leaveRadiusInput })
                .type(InputType.Number)
                .width('100%')
                .height(38)
                .backgroundColor('#F8FAFC')
                .borderRadius(8)
                .onChange((val: string) => {
                  this.leaveRadiusInput = val;
                })
            }
            .layoutWeight(1)

            Column({ space: 4 }) {
              Text('回家 (<米)')
                .fontSize(11)
                .fontColor('#475569')
              TextInput({ text: this.arriveRadiusInput })
                .type(InputType.Number)
                .width('100%')
                .height(38)
                .backgroundColor('#F8FAFC')
                .borderRadius(8)
                .onChange((val: string) => {
                  this.arriveRadiusInput = val;
                })
            }
            .layoutWeight(1)

            Column({ space: 4 }) {
              Text('旅游降频(km)')
                .fontSize(11)
                .fontColor('#475569')
              TextInput({ text: this.travelKmInput })
                .type(InputType.Number)
                .width('100%')
                .height(38)
                .backgroundColor('#F8FAFC')
                .borderRadius(8)
                .onChange((val: string) => {
                  this.travelKmInput = val;
                })
            }
            .layoutWeight(1)

            Column({ space: 4 }) {
              Text('通勤(秒)')
                .fontSize(11)
                .fontColor('#475569')
              TextInput({ text: this.intervalInput })
                .type(InputType.Number)
                .width('100%')
                .height(38)
                .backgroundColor('#F8FAFC')
                .borderRadius(8)
                .onChange((val: string) => {
                  this.intervalInput = val;
                })
            }
            .layoutWeight(1)
          }
          .width('100%')

          Button('保存配置')
            .width('100%')
            .height(40)
            .fontSize(14)
            .backgroundColor('#0F172A')
            .fontColor('#FFFFFF')
            .borderRadius(8)
            .onClick(() => {
              this.saveFormConfig();
            })
        }
        .width('100%')
        .padding(16)
        .backgroundColor('#FFFFFF')
        .borderRadius(14)

        // 4. 快捷联调与家庭状态查询卡片
        Column({ space: 10 }) {
          Text('一键联调测试（通过飞书通道下发）')
            .fontSize(15)
            .fontWeight(FontWeight.Bold)
            .fontColor('#0F172A')
            .width('100%')

          Row({ space: 8 }) {
            Button('查灯状态')
              .layoutWeight(1)
              .height(36)
              .fontSize(12)
              .backgroundColor('#F1F5F9')
              .fontColor('#0F172A')
              .onClick(() => {
                if (this.saveFormConfig()) {
                  this.monitor.sendManualCommand('状态').then((res) => {
                    this.showToast(res.ok ? '已发查询指令，请查看飞书群回复' : res.message);
                  });
                }
              })

            Button('查家庭成员')
              .layoutWeight(1)
              .height(36)
              .fontSize(12)
              .backgroundColor('#F1F5F9')
              .fontColor('#0F172A')
              .onClick(() => {
                if (this.saveFormConfig()) {
                  this.monitor.sendManualCommand('家庭').then((res) => {
                    this.showToast(res.ok ? '已查家庭状态，请查看飞书群回复' : res.message);
                  });
                }
              })
          }
          .width('100%')

          Row({ space: 8 }) {
            Button(`模拟「${this.memberNameInput || '我'}」离家`)
              .layoutWeight(1)
              .height(36)
              .fontSize(12)
              .backgroundColor('#FEF2F2')
              .fontColor('#B91C1C')
              .onClick(() => {
                if (this.saveFormConfig()) {
                  const dist = Number(this.leaveRadiusInput.trim()) || 1500;
                  this.monitor.sendManualGeofence('leave_home', dist + 150).then((res) => {
                    this.showToast(res.ok ? '已上报离家事件' : res.message);
                  });
                }
              })

            Button(`模拟「${this.memberNameInput || '我'}」回家`)
              .layoutWeight(1)
              .height(36)
              .fontSize(12)
              .backgroundColor('#F0FDF4')
              .fontColor('#15803D')
              .onClick(() => {
                if (this.saveFormConfig()) {
                  const dist = Number(this.arriveRadiusInput.trim()) || 100;
                  this.monitor.sendManualGeofence('arrive_home', Math.max(20, dist - 20)).then((res) => {
                    this.showToast(res.ok ? '已上报回家事件' : res.message);
                  });
                }
              })
          }
          .width('100%')
        }
        .width('100%')
        .padding(16)
        .backgroundColor('#FFFFFF')
        .borderRadius(14)

        // 5. 实时运行日志卡片
        Column({ space: 6 }) {
          Text('运行日志（最近 30 条）')
            .fontSize(15)
            .fontWeight(FontWeight.Bold)
            .fontColor('#0F172A')
            .width('100%')

          if (this.snapshot.logs.length === 0) {
            Text('暂无日志')
              .fontSize(12)
              .fontColor('#94A3B8')
              .width('100%')
          } else {
            ForEach(this.snapshot.logs, (line: string, index: number) => {
              Text(line)
                .fontSize(11)
                .fontColor('#334155')
                .width('100%')
            }, (line: string, index: number) => `${index}_${line}`)
          }
        }
        .width('100%')
        .padding(16)
        .backgroundColor('#FFFFFF')
        .borderRadius(14)
      }
      .width('100%')
      .padding({ left: 16, right: 16, top: 12, bottom: 28 })
    }
    .width('100%')
    .height('100%')
    .backgroundColor('#F1F5F9')
  }
}
