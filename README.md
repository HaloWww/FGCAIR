# FGCAir Home Assistant 自定义集成

FGCAir 是一个面向 FGCAir/机智云私有云空调的 Home Assistant 自定义集成。集成会创建标准 `climate` 实体，并可通过 Home Assistant HomeKit Bridge 同步到 HomeKit。

本项目不会在文档中公开任何真实账号、密码、token、DID、MAC、家庭 IP 或 Home Assistant 地址。下面所有示例值均为占位符。

## 0.1.1b1 更新

- 适配新版 Home Assistant 的温度接口和 HomeKit 风速映射。升级前请备份，替换完整组件后重启 Home Assistant Core。
- 按室内机排队发送指令。调温同时指定关机时优先关机，忽略该次温度。等待云端响应时已经收到的设备反馈优先。只有明确认证失效时才会刷新凭据并重发一次控制。
- 复用并发登录结果，自动刷新成功后保存会话。网络异常不再直接提示密码错误。状态监听断开后退避重连。
- 使用 MQTT 回报更新实体，减少重复的状态事件和缓存写入。开关状态由完整报文确认。集成启动后，首次收到完整上报前实体显示不可用。
- 选择外部温度后保留机内原始读数，禁止直接自引用和 FGCAir 空调之间的循环引用。

> **连接安全**　当前厂商接口通过明文 HTTP 传输登录和控制数据，MQTT 使用了 TLS，但未验证服务器证书及主机名。集成已移除请求和响应正文日志。使用前请评估传输风险，避免与其他服务共用密码。

## 功能

- 通过配置向导登录 FGCAir 账号。
- 自动保存 token，并在 token 失效时重新登录。
- 选择需要接入的室内机。
- 创建 Home Assistant `climate` 实体。
- 支持开关、目标温度、制冷、制热、除湿和风速控制。
- 支持选择当前室温来源，可使用空调自身室温或 HA 中已有温度实体。
- 使用 MQTT TLS 同步设备状态，模式和风速可通过设备主动广播实时更新。
- 主动状态查询用于刷新开关、目标温度和房间温度。
- 控制命令按单个属性逐条下发，降低设备拒绝或丢命令概率。
- 可通过 HomeKit Bridge 桥接到 Apple Home，除湿模式在 HomeKit 中显示为自动。

## 安装

把仓库中的目录复制到 Home Assistant 配置目录：

```text
custom_components/fgcair
```

复制后重启 Home Assistant。

## 添加集成

在 Home Assistant 中打开：

```text
设置 -> 设备与服务 -> 添加集成 -> FGCAir
```

配置向导参数：

| 参数 | 说明 | 示例 |
| --- | --- | --- |
| `username` | FGCAir/机智云账号，通常是手机号或用户名。 | `<your_username>` |
| `password` | FGCAir/机智云账号密码。 | `<your_password>` |
| `selected_dids` | 要创建实体的室内机列表。配置向导会显示可选设备。 | `<indoor_device_id>` |

配置完成后会生成每台室内机对应的 `climate` 实体和“当前室温来源”选择实体。

## 插件设置

进入已添加的 FGCAir 集成，打开“配置”或“选项”可调整运行参数。

| 参数 | 默认值 | 范围 | 说明 |
| --- | --- | --- | --- |
| `update_interval` | `300` 秒 | `10` 到 `3600` 秒 | MQTT 主动状态查询间隔。模式和风速会通过设备主动广播实时更新；间隔主要影响开关和温度的兜底刷新。 |

## Climate 实体

每台室内机会创建一个标准 `climate` 实体。

支持的 Home Assistant 功能：

| 功能 | 说明 |
| --- | --- |
| 开机/关机 | 写入 `Power_indoor_PK4`。 |
| 目标温度 | 写入 `Temp_indoor_PK4`，范围 `18` 到 `30` 摄氏度，步进 `0.5`。 |
| HVAC 模式 | 支持 `off`、`cool`、`heat`、`dry`，并提供 `auto` 作为 HomeKit 自动模式兼容别名。 |
| 风速 | 支持 `自动`、`1档`、`2档`、`3档`、`4档`、`5档`、`6档`。 |

控制时会按属性逐个调用云端控制接口。例如同时调整开关和目标温度时，会拆成多个单属性请求顺序发送。

## MQTT 状态同步

集成通过 FGCAir 私有云 MQTT TLS 通道读取设备状态，同时监听设备主动广播的短报文。

完整状态查询会同步以下状态到 Home Assistant：

| MQTT 状态 | HA 属性 | 说明 |
| --- | --- | --- |
| 开关状态 | `Power_indoor_PK4` | 用于刷新 `climate` 的 `hvac_mode` 是否为 `off`。 |
| 目标温度 | `Temp_indoor_PK4` | 用于刷新 `target_temperature`。 |
| 房间温度 | `Roomtemp_indoor_PK4` | 用于刷新 `current_temperature`。 |
| 模式 | `Mode_indoor_PK4` | 从 MQTT 状态字段解析制冷、除湿、制热。 |
| 风速 | `Speed_indoor_PK4` | 从 MQTT 状态字段解析自动和 1-6 档。 |

设备主动广播的短报文会实时同步以下状态，不需要等待下一轮主动查询：

| 短报文状态 | HA 属性 | 说明 |
| --- | --- | --- |
| 模式 | `Mode_indoor_PK4` | 制冷、除湿、制热切换后实时刷新。 |
| 风速 | `Speed_indoor_PK4` | 自动和 1-6 档切换后实时刷新。 |

## 当前室温来源

每台室内机会创建一个“当前室温来源”选择实体。

可选项：

| 选项 | 说明 |
| --- | --- |
| `自身室温` | 使用 MQTT 读取到的空调自身房间温度。 |
| HA 温度实体 | 使用 Home Assistant 中已有的 `sensor` 温度实体或 `climate` 实体的 `current_temperature`。 |

选择外部温度后，HA 与 HomeKit 显示所选实体的读数。重载后保留选择，并按需清除启动监听器。此选项不改变空调内部控温探头。收到空调新上报后选择仍然保留。外部实体缺失、不可用或读数无效时，临时显示空调自身室温。来源恢复后自动切回。

## 确认设备回报

从集成配置项下载诊断信息。每台室内机列出序号、完整报文计数（full_report_count）、距离最近一次完整报文的秒数（age_s）、过期标志（stale），以及该报文的开关、模式、风档、设定温度和原始室温。计数在集成重载后重新开始。诊断中的设定值来自 MQTT 完整报文，独立于 HA 在控制后即时显示的预期值。室温换算为摄氏度时，将 room_raw 除以 2 再减去 75。

集成每 30 秒检查一次最近完整上报，连续约三个查询周期无完整报文时标记为不可用，最短判定时间为 90 秒。仅收到风速、模式短报文时仍会等待完整上报。恢复收报后自动恢复可用。

## 空调风速

风速整合在 `climate` 实体的 `fan_mode` 中，不会额外创建其他设备。

风速支持：

| 档位 | 下发值 | 说明 |
| --- | --- | --- |
| `自动` | `0` | 自动风速。 |
| `1档` | `1` | 最低风速。 |
| `2档` | `2` | 低风速。 |
| `3档` | `3` | 中风速。 |
| `4档` | `4` | 高风速。 |
| `5档` | `5` | 中高风速。 |
| `6档` | `6` | 最高风速。 |

风速状态会通过 MQTT 回读。完整状态包和设备主动广播的短报文都会更新 `climate.fan_mode`。

## HomeKit Bridge

集成创建标准 Home Assistant `climate` 实体。要桥接到 HomeKit，请在 HomeKit Bridge 集成中选择对应的 `climate` 实体。

HomeKit 同步建议：

| 参数 | 建议 |
| --- | --- |
| `update_interval` | 默认 `300` 秒。模式和风速通过短报文实时更新，通常不需要为了它们降低主动查询间隔。 |
| 同步字段 | 开关、目标温度、当前室温、模式和风速。 |

HomeKit 中的模式显示为 `关闭`、`制冷`、`加热`、`自动`。其中 HomeKit 的 `自动` 对应设备的 `dry` 除湿模式；从 HomeKit 或 Home Assistant `auto` 切换到自动会向设备下发除湿。

HomeKit 中如果显示风速控制，可以按 7 段理解为 `1档`、`2档`、`3档`、`4档`、`5档`、`6档`、`自动`。其中 100% 对应自动风速，其余 1-6 档均匀分布。风速可以下发到设备，也会通过 MQTT 回读。

如果 Home App 仍保留旧模式或旧名称缓存，可在 Home Assistant 的开发者工具中调用 `homekit.reset_accessory`，只重建对应的 FGCAir `climate` 实体，不需要移除整个 HomeKit Bridge。集成会为 FGCAir 空调暴露 HomeKit `ConfiguredName`，重建后 Home App 可以继续保存自定义名称。

## 调试工具

仓库中的 `tools/fgcair_cli.py` 是脱敏后的本地调试工具，可用于登录、列出设备、控制设备、读取 MQTT 状态和记录 MQTT 报文。

使用前需要显式传入自己的账号密码或 uid/token：

```bash
python tools/fgcair_cli.py --username "<your_username>" --password "<your_password>" list
```

工具产生的 `.fgcair_*.json` 缓存和 `*.jsonl` 报文记录会被 `.gitignore` 忽略，不应提交到仓库。

## 服务

### `fgcair.refresh_token`

立即使用配置中的账号密码重新登录，并刷新保存的 token。

多个配置项同时加载时需指定 `config_entry_id`。只加载一个账号时可省略。

### `fgcair.test_control`

直接调用 FGCAir 控制接口，适合在开发者工具中排查设备是否可控。

| 参数 | 必填 | 说明 | 示例 |
| --- | --- | --- | --- |
| `config_entry_id` | 否 | 设备所属的 FGCAir 配置项，多账号重复绑定同一设备时必填。 | — |
| `did` | 是 | 设备须在所选配置项中启用。请勿公开设备 ID。 | `<device_did>` |
| `pk_index` | 否 | 数据点后缀，默认 `4`。 | `4` |
| `power` | 否 | 开关。 | `true` |
| `mode` | 否 | 模式。`0` 自动，`1` 制冷，`2` 除湿，`3` 通风，`4` 制热。 | `1` |
| `temperature` | 否 | 目标温度，范围 `18` 到 `30`。 | `26` |
| `speed` | 否 | 风速。`0` 自动，`1` 超低，`2` 低档，`3` 中档，`4` 高档，`5` 中高，`6` 超高。 | `0` |

示例：

```yaml
service: fgcair.test_control
data:
  did: "<device_did>"
  pk_index: 4
  power: true
  temperature: 26
```

## 参数速查

| 名称 | 位置 | 说明 |
| --- | --- | --- |
| `username` | 配置向导 | FGCAir/机智云账号。 |
| `password` | 配置向导 | FGCAir/机智云密码。 |
| `selected_dids` | 配置向导 | 选择需要接入的室内机。 |
| `update_interval` | 插件选项 | MQTT 状态查询间隔，单位秒。 |
| `temp_source_entity_id` | 状态缓存 | 当前室温来源实体 ID，由选择实体维护。 |
| `Power_indoor_PK4` | 控制/状态 | 开关状态。 |
| `Temp_indoor_PK4` | 控制/状态 | 目标温度。 |
| `Roomtemp_indoor_PK4` | 状态 | 房间温度原始值。 |
| `Mode_indoor_PK4` | 控制/状态 | 模式。MQTT 完整状态包和短报文都会更新该字段。 |
| `Speed_indoor_PK4` | 控制/状态 | 风速。MQTT 完整状态包和短报文都会更新该字段。 |

## 隐私与脱敏

请不要在 issue、日志或截图中公开以下信息：

- FGCAir/机智云账号和密码。
- token、uid、session 信息。
- 设备 DID、gateway DID、passcode、MAC、mesh ID。
- 家庭公网 IP、内网 IP、Home Assistant 地址。
- HomeKit 配对码或实体唯一 ID。

提交问题时建议使用以下占位符：

```text
username: <redacted_username>
token: <redacted_token>
did: <redacted_device_did>
gateway_did: <redacted_gateway_did>
mac: <redacted_mac>
home_assistant_url: <redacted_ha_url>
```

## 排查

如果配置向导或状态同步异常，请检查 Home Assistant 日志中的 `custom_components.fgcair` 记录。

常见方向：

| 现象 | 检查项 |
| --- | --- |
| 配置向导无法打开 | 确认文件已复制到 `custom_components/fgcair` 并重启 HA。 |
| 登录失败 | 检查账号密码是否正确，或调用 `fgcair.refresh_token`。 |
| HomeKit 状态不刷新 | 检查 MQTT 后台是否有状态更新；开关和温度可临时降低 `update_interval` 测试。 |
| 目标温度/开关不同步 | 检查 MQTT 后台是否有 `FGCAir MQTT` 相关日志。 |
| 当前室温不对 | 检查“当前室温来源”选择实体是否选择了正确温度实体。 |

## 离线测试

在仓库根目录使用 Python 3.11 或更新版本运行以下命令。测试使用模拟设备和模拟云端，无需 Home Assistant 实例或真实登录信息。

~~~bash
python -m unittest discover -s tests -v
~~~

## 图标

集成图标按 Home Assistant 自定义集成品牌图规范放置在：

```text
custom_components/fgcair/brand/icon.png
custom_components/fgcair/brand/logo.png
```

## 支持项目

这个集成是在实际设备调试和反复验证中慢慢做出来的。为了摸清 FGCAir 的控制和状态同步逻辑，开发过程中消耗了不少云端 token，也花了不少时间做抓包、验证和 HomeKit 适配。

如果这个项目刚好帮你解决了问题，并且你愿意支持后续维护，可以随意打赏一点。完全自愿，不影响使用，也没有任何强制要求。

| 微信 | 支付宝 |
| --- | --- |
| ![微信打赏](docs/assets/wechat-donation.jpeg) | ![支付宝打赏](docs/assets/alipay-donation.jpeg) |
