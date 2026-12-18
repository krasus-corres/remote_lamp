# Remote Lamp — HarmonyOS NEXT × 飞书免穿透 × 本地 Home Assistant 全屋智能自动化

一套完全自托管、**零公网 IP / 零内网穿透**的个人「人车家」全屋智能控制系统，由 **HarmonyOS NEXT 原生 ArkTS App**、**飞书长连接中转层** 与 **Ubuntu 24 小时主机（Home Assistant + 本地离线语音识别 + 本地 Ollama 语义理解 + 局域网 Wi-Fi 双引擎存在感知）** 构成。

---

## 核心特性

1. **双引擎「离家 / 回家」自动化（既不误判，也不漏判）**
   - **主引擎 — 华为路由器 Home Assistant `device_tracker` 权威追踪（零息屏误判）**：
     - 接入 `ha-huawei-router`（适配华为凌霄子母路由 Q6 / Q7 / BE3 / AX3 等），每 15 秒直接读取路由器真实 Wi-Fi 关联表；
     - 手机息屏放桌上数小时不回 ping 在路由器中依然为 `home`（0 息屏误判），路由器重启 `unavailable` 自动跳过；
     - **离家兜底**：全员真实断连路由器 Wi-Fi 满 5 分钟即自动触发离家模式（全屋关灯 + 关空调）并飞书播报，彻底不依赖手机 App 长期保活；
     - **回家秒开**：家里原为全员离家时，首位成员连上家庭 Wi-Fi 15 秒内自动开客厅大灯；
     - 未配置 `router_trackers` 时自动降级为跨网段局域网 IP 探测（仅做回家快检与在线校准）。
   - **加速引擎 — HarmonyOS NEXT 无感硬件地理围栏（API 14 `FenceExtensionAbility`）**：
     - 零状态栏常驻通知，支持「无感硬件围栏」与「实时距离省电（5 档自适应 20s~6h）」双模式一键切换；
     - 硬件围栏边沿事件无条件透传给服务端，消除漏报导致的本地死锁；若发生室内 GPS 漂移误报离家，服务端结合华为路由器实时状态自动拦截；开车驶出 1.5km 且路由器确认全员断连时，无需等 5 分钟直接秒级提前关灯关空调。
2. **飞书群高自由度本地离线语音控制**
   - 飞书私人群直接发语音 → 本地 `sherpa-onnx`（SenseVoice-Small INT8）~0.15s 离线转文字（音频本地保留 7 天自动清理）；
   - **第一级规则引擎 (~1ms)** + **第二级本地 Ollama (`qwen3.5:4b`) 语义兜底**：
     - 支持全部灯具开关/亮度/色温/情景模式（阅读·月光·电视·温馨·冬暖·夏凉）；
     - 支持全部空调开关/温度（16~30°C）/模式（制冷·制热·除湿·送风）/风速；
     - 支持排除句式（如「除了书房灯其他灯都关了」）、脉冲点动开关（如单次呼梯不误报）及专属设备语音开放。
3. **瞬时闭环验真 & 防与手动操作打架**
   - 下发开关指令后 2 秒批量回读 Home Assistant 真实状态，丢包自动单次补发，离线设备立即告警，绝不报假成功；
   - 通过比对 HA `last_changed` 时间戳 + 4.5 秒瞬时窗口结束，**绝不在后台长期蹲守**，彻底避免用户手动开灯后被系统再次误关。
4. **严格隐私与凭证隔离**
   - 所有真实密钥（`.env`）、设备实体 ID（`devices.yaml`）、Home Assistant 数据（`ha_config/`）、状态记录（`household_state.json`）及语音缓存（`.voice_cache/`）均在 `.gitignore` 中严格排除。

---

## 目录结构

- `feishu_bot.py`：飞书 WebSocket 长连接、私人群 Webhook 轮询与局域网 Wi-Fi 双引擎主服务
- `command_router.py`：地理围栏 JSON 路由、高自由度中文语音规则与多设备分发
- `ha_client.py`：Home Assistant REST API 客户端（闭环验真、空调/灯光精细参数、脉冲开关）
- `household.py` / `lan_presence.py`：多成员 AND/OR 聚合状态机与跨网段 Wi-Fi 探测
- `voice_asr.py` / `llm_intent.py`：本地离线中文 ASR 与本地 Ollama 意图解析
- `config.py` / `cli.py`：配置热重载与命令行诊断/演练工具
- `harmony_app/`：HarmonyOS NEXT（API 14 Stage 模型）ArkTS 手机端工程，详见 [harmony_app/HARMONY_INSTALL_GUIDE.md](harmony_app/HARMONY_INSTALL_GUIDE.md)
- `.env.example` / `devices.yaml.example` / `remote-lamp.service.example`：脱敏配置与 systemd 模板

---

## 快速部署（Ubuntu 端）

1. **准备环境与配置**：
   ```bash
   python3 -m venv .venv
   ./.venv/bin/pip install lark-oapi requests PyYAML python-dotenv sherpa-onnx soundfile

   cp .env.example .env
   chmod 600 .env
   cp devices.yaml.example devices.yaml
   # 按注释在 .env 和 devices.yaml 中填入你自己的凭证与 Home Assistant 实体 ID
   ```
2. **健康检查与演练**：
   ```bash
   ./.venv/bin/python cli.py check
   ./.venv/bin/python cli.py status
   ./.venv/bin/python cli.py mode leave_home --dry-run
   ```
3. **前台运行或配置 systemd 开机自启**：
   ```bash
   ./.venv/bin/python feishu_bot.py

   # 或按需修改 remote-lamp.service.example 中的用户名与路径后启用常驻服务：
   sudo cp remote-lamp.service.example /etc/systemd/system/remote-lamp.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now remote-lamp
   ```
