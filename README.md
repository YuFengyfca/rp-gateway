# RP Gateway

自建远程电话与短信网关：将带 SIM 卡的 Android 设备接入 SIP/PBX，并通过浏览器使用电话、短信和来电通知。

仓库只保存源码、模板、构建脚本和测试。域名、服务器地址、账号、密码、推送密钥、设备认证和 SIM 标识都在部署主机本地配置，不写入 Git。

## 先选安装阶段

不要在第一次安装时填写生产环境的全部参数。每个阶段只准备它真正需要的东西：

| 阶段 | 命令 | 需要填写 | 得到什么 |
| --- | --- | --- | --- |
| 本地预览 | `./install.sh quickstart` | 无 | 本地电话／短信网页预览、依赖和一个受保护的运行文件 |
| 本地开发 | `./install.sh prepare`、`./install.sh init` | 设备 API 凭据（运行短信控制台时） | Python 环境和本地状态目录 |
| 生产上线 | `./install.sh server`、`./install.sh production-check --strict` | HTTPS、PBX、设备认证、数据库和密钥 | 可部署的源码暂存和可作为门禁的缺项检查 |
| Android 体检 | `./install.sh android-check` | 无 | 分别显示 JDK、SDK、platform/build-tools 和 ADB 的状态 |

真实远程电话不能省略 HTTPS、PBX 或设备认证：它们分别负责浏览器安全上下文、SIP 信令路由和设备身份。这些是运行条件，不是安装器故意增加的表格。

## 最快看到网页

需要 Python 3.9+ 和网络连接；Git 用于记录提交和升级，浏览器下载的 ZIP 也可以直接安装。Python 3.10+ 才支持短信 Web Push 依赖。

```bash
git clone https://github.com/YuFengyfca/rp-gateway.git
cd rp-gateway
chmod +x install.sh
./install.sh quickstart
```

命令会依次完成：

1. 检查主机工具并创建 `.venv`；
2. 安装服务端依赖；
3. 在 `.rp-gateway-runtime/install.env` 生成一个权限为 `600` 的本地运行文件；
4. 在 `127.0.0.1:8787` 启动网页预览。

预览是只读 UI，不连接设备、不拨号、不发送短信。按 `Ctrl-C` 结束；之后可以运行 `./install.sh production-check` 查看生产还缺什么。

如果只想准备环境而不启动网页：

```bash
./install.sh prepare
./install.sh init
source .venv/bin/activate
```

`install.env` 被 `.gitignore` 排除，重复运行 `init` 不会覆盖现有值；确认需要重建时才使用 `./install.sh init --force`。

## 目录与能力

```text
phone-gateway/                 网页、SIP/PBX、短信存储、通知和测试
device/gsm2sip/                语音网关：GSM ↔ SIP、通话音频和 Magisk 模块
device/android-sms-gateway/    短信网关：Android SMS API、收件和 webhook
device/dontmove-kit/           macOS USB/AT/音频辅助工具
install.sh                     主机准备、预览、检查、暂存和 Android 构建入口
requirements.txt               服务端 Python 依赖
SECURITY.md                    凭据、权限和部署安全要求
```

`device/gsm2sip` 和 `device/android-sms-gateway` 是两条不同能力链：前者负责语音，后者负责短信。某个安装包只包含其中一个目录时，不应把目录差异当成源码损坏；安装脚本会自动识别可用的 Android 构建入口。

## 服务端部署

先暂存源码，不会启用 systemd、写入 Nginx/Asterisk，也不会读取或生成生产密钥：

```bash
sudo ./install.sh server --prefix /opt/rp-gateway
```

如果源码来自没有 `.git` 的 ZIP，建议同时记录 ZIP 的 SHA-256：

```bash
sha256sum rp-gateway.zip
sudo ./install.sh server --prefix /opt/rp-gateway \\
  --source-sha256 <ZIP_SHA256>
```

安装清单会同时写入 `source_sha256` 和暂存源码树的 `source_tree_sha256`；没有显式传入 ZIP 摘要时，前者会标记为 `not-provided`。

然后在部署主机本地完成生产配置：

1. 准备 HTTPS 域名和证书；
2. 准备 Asterisk/PBX、SIP 账号和路由；
3. 准备 Android 设备认证参数；
4. 准备数据库和加密密钥；
5. 复制并修改 `phone-gateway/private-server.config.yml`，再运行只读检查；
6. 先验证登录、SIP 注册、短信历史和通知订阅，再做真实电话验收。

查看缺项，不做变更。默认模式返回 0，适合人工查看：

```bash
./install.sh production-check
```

作为自动发布或启动前门禁时使用严格模式；任一生产条件缺失都会返回非零：

```bash
./install.sh production-check --strict
```

环境变量 `RP_GATEWAY_DOMAIN`、`RP_GATEWAY_PBX_ENDPOINT`、`RP_GATEWAY_DEVICE_AUTH_FILE` 和 `RP_GATEWAY_CONFIG_FILE` 可用于让检查器显示已提供的项目。真正的服务配置仍以部署主机上的权限文件为准。检查器还会校验 HTTPS 域名格式、PBX 协议、证书和认证文件权限；这能在启动前发现“文件存在但格式或权限不安全”的问题。

仓库内的 systemd 和 Nginx 文件是模板，不是已经适配目标服务器的生产文件。如果检查器提示模板仍含历史示例路径或域名，先替换 `/opt/smsgate-private`、旧域名和端口，再复制到 `/etc/systemd/system` 或 Nginx 配置目录。安装器不会自动覆盖正在运行的服务。

## Android 构建

### 语音网关

需要 JDK 17+、Android SDK 和可用的 Gradle Wrapper。先运行只读体检，安装器会把“能否构建”和“能否安装到设备”分开报告：

```bash
./install.sh android-check
./install.sh android-check --strict       # JDK/SDK 不完整时返回非零
./install.sh android-check --install-ready # 额外要求 ADB
```

没有 Java 或 Android SDK 时，安装器会在 Gradle 启动前直接报告缺项；ADB 只在安装到实体设备时需要：

```bash
./install.sh android-build debug
./install.sh android-build release
```

等价的直接入口是 `device/gsm2sip/build.sh`。产物包括 APK 和 Magisk 模块；脚本不会自动选择或安装到设备。

### 短信网关

如果源码包没有语音目录，或只想明确构建短信应用：

```bash
./install.sh android-build sms debug
./install.sh android-build sms release
```

等价的直接入口是 `device/android-sms-gateway/gradlew`。短信应用的签名、Firebase 或私有服务器参数仍按该目录自己的 README 配置。

设备安装前先确认目标序列号：

```bash
adb devices
adb -s <serial> push <artifact> /sdcard/
```

不会在多个 Android 设备之间猜测目标，也不会把新设备静默替换成旧设备。

## 本地短信控制台

短信控制台使用本地状态目录保存设备 API 凭据和加密收件。首次配置由控制台自身完成，不把密码写入命令行历史：

```bash
python3 phone-gateway/sms_dashboard.py --state-dir .rp-gateway-runtime/dashboard-state setup
python3 phone-gateway/sms_dashboard.py --state-dir .rp-gateway-runtime/dashboard-state check
python3 phone-gateway/sms_dashboard.py --state-dir .rp-gateway-runtime/dashboard-state serve
```

它默认只监听回环地址。要通过公网访问，必须放在已认证的 HTTPS 反向代理后；不要为了省配置启用公网明文 HTTP。

## 检查与测试

```bash
./install.sh check
./install.sh test
```

核心测试覆盖短信存储、鉴权和控制台。硬件、ADB、JDK、SIP、浏览器媒体、锁屏通知和真实蜂窝电话仍需在目标环境单独验证；单元测试通过不能代替对端可听性或短信送达回执。

## 升级、回滚和卸载

```bash
git pull --ff-only
./install.sh prepare
```

升级服务端前先停止本项目的 systemd 单元并通过配置检查。回滚使用已验证的 Git 提交：

```bash
git log --oneline --decorate -10
git checkout <known-good-commit>
```

卸载只删除本项目创建的服务、虚拟环境和安装目录；数据库、证书、推送订阅和设备上的模块要按部署记录单独处理。

## 安全边界

- 不提交 `.env`、私钥、推送密钥、Cookie、数据库、日志、APK/JAR 构建产物和运行时状态。
- 浏览器入口使用 HTTPS；生产环境不要启用明文 HTTP。
- 设备认证、SIM 卡槽、网页显示名和历史来源是不同字段，不能互相猜测或覆盖。
- 先做只读检查，再做配置变更；失败时只恢复本轮实际修改的文件和服务。
- HTTP 200、SIP 202 或“已提交”都不能单独证明蜂窝拨号、短信发送或来电通知已经到达用户设备。

## 许可证

仓库包含本项目代码和带独立许可的第三方组件。重新分发前请阅读 `SECURITY.md`、`phone-gateway/voice/THIRD_PARTY_NOTICES.txt` 以及各子目录的上游许可文件。
