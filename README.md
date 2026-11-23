# RP Gateway

自建远程电话与短信网关：将带 SIM 卡的 Android 设备接入 SIP/PBX，并通过浏览器使用电话、短信和来电通知。

仓库只保存源码、模板、构建脚本和测试。域名、服务器地址、账号、密码、推送密钥、设备认证和 SIM 标识都在部署主机本地配置，不写入 Git。

## 先选安装方式

安装器把“依赖准备、生产配置、设备登记、源码暂存、检查和测试”拆成菜单项，但一键向导会按正确顺序自动执行。第一次运行直接打开菜单：

```bash
chmod +x install.sh
./install.sh
```

菜单的作用是让重复部署可恢复：

1. **一键安装向导**：检查并安装可自动处理的系统包，创建 Python 环境，询问部署模式、域名、证书、PBX、认证文件和设备清单，最后暂存源码并做生产检查。
2. **修改域名／PBX／设备清单**：复用已有值，只改需要变更的参数，不必从头输入。
3. **自动安装系统依赖**：在 Debian/Ubuntu 使用 `apt-get`，在 macOS 使用 Homebrew；已有工具会跳过。
4. **暂存服务端源码**：把当前源码复制到目标目录并写入版本和源码指纹，不启用未知的生产服务。
5. **生产严格检查**：把缺少的 HTTPS、PBX、设备认证和配置直接列出来，并用非零退出码阻止误上线。
6. **Android 检查／构建**、**核心测试**、**网页预览**：作为独立菜单项运行，失败不会伪装成部署成功。

也可以直接调用向导：

```bash
./install.sh install
```

安装器会记住上一次写入 `.rp-gateway-runtime/install.env` 的值；重新运行时，域名、PBX 和文件路径会作为默认值显示。密码使用隐藏输入，运行文件权限为 `600`，不会写入 Git。没有 TTY 时不启动菜单，直接使用显式命令，便于 CI 或远程脚本调用。

菜单里的“一键安装向导”会自动完成环境检查、Python 依赖、配置保存、源码暂存和严格生产检查。生产模式检查不通过时命令返回非零，避免把“源码已复制”误报成“服务已上线”。需要覆盖已有暂存目录时，向导会单独询问；脚本不会静默删除已有目录。

实际生产环境仍有无法替用户猜测的输入，例如真实域名、证书、PBX 账号和设备认证。向导会询问并校验这些值，但不会把示例值当成可上线配置。

### 从 GitHub 一条命令开始

仓库公开后，可以在目标主机直接下载并启动向导：

```bash
curl -fsSL https://raw.githubusercontent.com/YuFengyfca/rp-gateway/main/bootstrap.sh | bash
```

脚本默认把源码放在当前目录的 `rp-gateway`，也可以指定目录或分支：

```bash
curl -fsSL https://raw.githubusercontent.com/YuFengyfca/rp-gateway/main/bootstrap.sh | bash -s -- \\
  --dir /opt/rp-gateway-source --ref main
```

更新已有目录时显式使用 `--update`。私有仓库不能依赖浏览器登录态，目标主机需要先配置 Git 凭据助手、SSH key 或 GitHub CLI 登录状态；`bootstrap.sh` 不读取或保存令牌。

## 分阶段命令

需要脚本化或只执行其中一段时，可以使用下面的命令：

| 阶段 | 命令 | 需要填写 | 得到什么 |
| --- | --- | --- | --- |
| 一键部署向导 | `./install.sh one-click` | 生产模式下填写域名、PBX、认证和设备 | 自动准备、配置、暂存并检查 |
| GitHub 下载并安装 | `./bootstrap.sh` | GitHub 访问凭据（私有仓库） | 下载源码后启动一键向导 |
| 本地预览 | `./install.sh quickstart` | 无 | 本地电话／短信网页预览、依赖和一个受保护的运行文件 |
| 本地开发 | `./install.sh prepare`、`./install.sh init` | 设备 API 凭据（运行短信控制台时） | Python 环境和本地状态目录 |
| 生产上线 | `./install.sh server`、`./install.sh production-check --strict` | HTTPS、PBX、设备认证、数据库和密钥 | 可部署的源码暂存和可作为门禁的缺项检查 |
| 系统依赖 | `./install.sh system-deps production` | 安装确认、管理员权限 | 自动补齐 nginx、openssl、curl、zip 等缺项 |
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

如果只想自动补齐宿主机工具，不运行配置向导：

```bash
./install.sh system-deps base
./install.sh system-deps production
./install.sh system-deps android
```

系统包安装只在检测到缺项并得到交互确认后执行；已有服务不会被安装器自动改配置。生产模式只有在 PBX 地址指向本机时才会把 `asterisk` 列入可自动安装项，外部 PBX 仍按已有服务处理。

需要无人值守安装已知系统包时，可以传入 `--yes`。它只跳过“是否安装缺少系统包”和“是否覆盖已有暂存目录”的确认，不会替你填写域名、PBX、证书或设备认证：

```bash
./install.sh system-deps production --yes
./install.sh install --yes
```

## 目录与能力

```text
phone-gateway/                 网页、SIP/PBX、短信存储、通知和测试
device/gsm2sip/                语音网关：GSM ↔ SIP、通话音频和 Magisk 模块
device/android-sms-gateway/    短信网关：Android SMS API、收件和 webhook
device/dontmove-kit/           macOS USB/AT/音频辅助工具
bootstrap.sh                   从 GitHub 下载源码并启动一键向导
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

然后在部署主机本地完成生产配置。推荐直接运行 `./install.sh install`，向导会按顺序填写并保存以下项目：

1. HTTPS 公开地址；如果存在 `/etc/letsencrypt/live/<域名>/`，自动填入证书和私钥路径；
2. PBX 地址和可选账号；密码使用隐藏输入；
3. 设备认证文件与生产配置文件路径；
4. 已连接 ADB 设备的显示名和序列号；未连接时也可以先录入清单，之后再补序列号；
5. 本地运行文件和权限为 `600` 的设备清单。

向导完成后会自动暂存源码并运行严格检查。它不会伪造证书、猜测 PBX 密码、自动选择 Android 设备，也不会在未知目录覆盖已有服务；这些动作需要真实输入或显式覆盖确认。暂存目录由向导询问并保存到 `RP_GATEWAY_INSTALL_PREFIX`，默认是 `/opt/rp-gateway`。

只查看当前已经保存的非敏感配置：

```bash
./install.sh summary
```

完成配置后仍需验证登录、SIP 注册、短信历史和通知订阅，再做真实电话验收。

查看缺项，不做变更。默认模式返回 0，适合人工查看：

```bash
./install.sh production-check
```

作为自动发布或启动前门禁时使用严格模式；任一生产条件缺失都会返回非零：

```bash
./install.sh production-check --strict
```

环境变量 `RP_GATEWAY_DOMAIN`、`RP_GATEWAY_PBX_ENDPOINT`、`RP_GATEWAY_DEVICE_AUTH_FILE`、`RP_GATEWAY_DEVICE_INVENTORY` 和 `RP_GATEWAY_CONFIG_FILE` 可用于让检查器显示已提供的项目。真正的服务配置仍以部署主机上的权限文件为准。检查器还会校验 HTTPS 域名格式、PBX 协议、证书、认证文件和设备清单权限；这能在启动前发现“文件存在但格式或权限不安全”的问题。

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
