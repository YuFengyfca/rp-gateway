# RP Gateway

自建远程电话与短信网关：把带 SIM 卡的 Android 设备接入 SIP/PBX，并通过浏览器访问电话、短信和来电通知。

仓库只保存源码、配置模板、构建脚本和测试。域名、服务器地址、账号、密码、推送密钥、设备名与 SIM 标识都在部署时填写，不写入仓库。

## 能做什么

- 浏览器拨号、接听、挂断、静音和通话数字键
- SIP/PBX 与蜂窝电话之间的呼入、呼出和双向语音桥接
- SMS 收件、发送、分页历史和加密入库
- 浏览器来电通知与重新打开页面后的来电状态恢复
- Android 网关 APK、Magisk 模块和 ADB 安装辅助
- 音频路由、媒体、通知、短信和恢复流程的检查脚本

## 目录

```text
phone-gateway/        网页、SIP/PBX、短信服务、通知服务和测试
device/gsm2sip/       Android GSM-to-SIP 网关、Gradle 构建和 Magisk 模块
device/dontmove-kit/  macOS/USB/音频桥接辅助工具
install.sh            主机环境准备、服务端暂存和 Android 构建入口
requirements.txt      服务端 Python 依赖
SECURITY.md           凭据、权限和部署安全要求
```

## 最快安装

需要 Git、Python 3.9+ 和网络连接。短信服务支持 Python 3.9；来电 Web Push 需要 Python 3.10+。命令不会拨号、发送短信或自动修改生产服务。

```bash
git clone https://github.com/YuFengyfca/rp-gateway.git
cd rp-gateway
chmod +x install.sh
./install.sh
```

默认命令会执行 `check` 和 `prepare`：创建本地虚拟环境、安装 Python 依赖、检查构建工具，并给出下一步命令。重复执行是安全的。

### 一键准备全部本地依赖

```bash
./install.sh prepare
source .venv/bin/activate
```

### 服务端部署

服务端需要一台 Linux 主机、已配置的 HTTPS 证书、Nginx、Asterisk/PBX，以及由部署者生成的随机密钥。仓库不能替你猜测这些值，因此脚本只负责复制经过 Git 跟踪的源码，不会覆盖现有服务，也不会启用未配置的 systemd 单元。

```bash
sudo ./install.sh server --prefix /opt/rp-gateway
```

然后按下面顺序配置：

1. 在独立的权限目录中创建服务端密钥文件，权限设为 `600`；不要把真实值写入 Git 工作区。
2. 复制并修改 `phone-gateway/private-server.config.yml`，填入数据库、设备认证和上游服务参数。
3. 按实际域名和证书修改 `phone-gateway/rp/nginx-rp.conf`、`phone-gateway/nginx-handset.conf` 及相关 systemd 单元。
4. 先运行配置脚本的只读检查，再安装服务；确认 Asterisk 空闲后再执行生产配置。
5. 通过 HTTPS 打开网页，先检查登录、SIP 注册、短信历史和通知订阅，再做一通人工电话验收。

服务端源代码位置、域名和设备标识均可自定义；网页显示名与认证身份、路由键、数据库键保持分离。

### Android 网关构建

Android 构建机需要 JDK 17+、Android SDK、Gradle Wrapper 和（可选）Go。首次准备环境：

```bash
cd device/gsm2sip
sudo ./setup.sh
```

构建 APK 和 Magisk 模块：

```bash
./build.sh                 # debug
./build.sh release         # release
```

产物：

- `device/gsm2sip/gateway.apk`
- `device/gsm2sip/gateway-magisk.zip`

脚本默认不会在连接多个 Android 设备时猜测目标。需要安装到指定设备时，先查看序列号：

```bash
adb devices
adb -s <serial> push device/gsm2sip/gateway-magisk.zip /sdcard/
```

随后在设备上的 Magisk 中安装模块并重启；模块安装后再打开网关 App，填写 SIP 服务器、账号、密码和本机号码。真实凭据只保存在设备或服务端的权限目录中。

也可以使用仓库根目录的统一入口：

```bash
./install.sh android-build debug
./install.sh android-build release
```

### macOS 辅助工具

如果需要 USB/AT/音频桥接：

```bash
cd device/dontmove-kit
./install.sh
./doctor.sh
./start_cellbridge.sh
```

这部分依赖 macOS 的 Xcode Command Line Tools、Python、pyusb 和可用的 USB 设备。脚本会先检查依赖，不会把密码写入仓库。

## 检查与测试

```bash
./install.sh check
./install.sh test
```

针对单个层级也可以直接运行：

```bash
python3 -m unittest discover -s phone-gateway -p 'test_gateway_sms.py'
python3 -m unittest discover -s phone-gateway -p 'test_sms_dashboard.py'
```

安装脚本默认只运行不依赖外部设备的核心短信存储、鉴权和控制台测试。硬件、ADB、JDK、SIP、浏览器媒体和真实来电测试需要在目标环境单独运行；通过单元测试不能替代真实设备上的 SIP 注册、蜂窝接通、对端可听性和锁屏通知验收。

## 升级、回滚和卸载

升级前先保存服务端配置和运行状态：

```bash
git pull --ff-only
./install.sh prepare
```

服务端升级应先停止本次项目的 systemd 单元，完成配置校验后再启动；不要用 `git clean -fdx` 清理含有密钥或运行状态的目录。回滚使用已验证的 Git 提交：

```bash
git log --oneline --decorate -10
git checkout <known-good-commit>
```

卸载只删除本项目创建的服务、虚拟环境和安装目录；数据库、证书、推送订阅及设备上的 Magisk 模块需要按部署记录单独处理。

## 安全边界

- 不提交 `.env`、私钥、推送密钥、Cookie、数据库、日志、APK/JAR 构建产物和运行时状态。
- 浏览器入口必须使用 HTTPS；生产环境不要启用明文 HTTP。
- 设备认证、SIM 卡槽选择、网页显示名和历史来源是不同字段，不能互相猜测或覆盖。
- 先做只读检查，再做配置变更；配置失败时恢复本轮实际修改的文件和服务。
- 任何“发送短信”“拨号”“接听”测试都要有独立的设备回执，HTTP 200 或 SIP 202 不能单独证明蜂窝操作成功。

## 许可证

仓库包含本项目代码和带独立许可的第三方组件。重新分发前请阅读 `SECURITY.md`、`phone-gateway/voice/THIRD_PARTY_NOTICES.txt` 以及各子目录的上游许可文件。
