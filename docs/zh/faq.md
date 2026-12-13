# FAQ

## 管理面板相关

### 当管理面板打开时遇到 404 错误

在 [release](https://github.com/AstrBotDevs/AstrBot/releases) 页面下载 `LKMBot-vxxxxx-dashboard.zip`，解压拖到 `LKMBot/data` 下。还不行请重启电脑（来自群里的反馈）


### 面板登录

面板没有独立账号或密码：管理员从桌面客户端的社区后台入口打开，宿主自动换取一次性 SSO 票据。直接打开面板地址会提示不可用。

## LKMBot 使用相关

### 如何让 LKMBot 控制我的 Linux 电脑？

1. 在 LKMBot WebUI 的 `配置文件` 中选择机器人使用的配置文件，进入 `AI → 能力 → 使用电脑能力`，将 `运行环境` 设为 `local`。此处需要使用 LKMBot 内置 AI。
2. 在同一配置文件的 `访问控制 → 管理员 → 管理员 ID` 中添加你的用户 ID（可以通过 `/sid` 指令获取）。
3. 点击右下角的 `保存配置` 按钮。

> [!TIP]
> LKMBot 为了安全起见，运行环境选择 `local` 时，默认仅允许 LKMBot 管理员使用电脑能力。
> 运行环境可以选择 `sandbox`，此时所有用户都可以使用电脑能力（在一个隔离的沙箱中）。详情请看 [LKMBot 沙箱环境](./use/bot-agent-sandbox.md)

### 通过 LKMBot 桌面客户端安装的 LKMBot，data 目录在哪？

在家目录下的 `.bot` 目录下。

- Linux: `/home/你的用户名/.bot`

### 通过 LKMBot Launcher 安装的 LKMBot，data 目录在哪？

如果是旧版本的 LKMBot Launcher（Powershell），data 目录就在 Launcher bat 脚本的同级目录下。

如果是新版本的 LKMBot Launcher（可视化），data 目录在家目录下的 `.astrbot_launcher` 目录下。

- Linux: `/home/你的用户名/.astrbot_launcher`

### 机器人在群聊无法聊天

1. 群聊情况下，由于防止消息泛滥，不会对每条监听到的消息都回复，请尝试 @ 机器人或者使用唤醒词来聊天，比如默认的 `/`，输入 `/你好`。

### 没有权限操作管理员指令

1. `/name, /provider, /dashboard_update, /op, /deop, /persona, /llm, /plugin, /model, /groupnew` 等是默认的管理员指令。可以通过 `/sid` 指令得到用户的 ID，然后在 `配置文件` 中选择机器人使用的配置文件，在 `访问控制 → 管理员 → 管理员 ID` 中添加该 ID，并点击右下角的 `保存配置`。

### 本地渲染 Markdown 图片（t2i）时中文乱码

可以自定义字体。详见 -> [#957](https://github.com/AstrBotDevs/AstrBot/issues/957#issuecomment-2749981802)

推荐 [Maple Mono](https://github.com/subframe7536/maple-font) 字体。

### API 返回的 completion 无法解析

这是由于供应商的 API 返回了空文本，尝试以下步骤：

1. 检查 API Key 是否仍然有效
2. 检查是否达到 API 调用限制或配额
3. 检查网络连接
4. 尝试 `reset`
5. 降低最大对话次数设置
6. 切换使用同一供应商的其他模型，或不同供应商的模型

## 插件相关

### 插件安装不上

1. 插件通过 GitHub 安装，在国内访问 GitHub 确实有时候连不上。可以在 `设置 → 网络 → 代理与依赖源 → HTTP 代理` 中配置代理并保存；也可以在同一页面设置 `GitHub 加速地址`，或直接下载插件压缩包后在插件页安装。

### 安装插件后报错 `No module named 'xxx'`

![image](https://files.bot.app/docs/source/images/faq/image.png)

这个是因为插件依赖的库没有被正常安装。一般情况下，LKMBot 会在安装好插件后自动为插件安装依赖库，如果出现了以下情况可能造成安装失败：

1. 网络问题导致依赖库无法下载
2. 插件作者没有填写 `requirements.txt` 文件
3. Python 版本不兼容

解决方法：

结合报错信息，参考插件的 README 手动安装依赖库。你可以在 LKMBot WebUI 的 `数据与日志 → 日志 → 安装 pip 库` 中安装依赖库。

在弹窗中填写库名，按需填写 PyPI 软件仓库链接，然后点击 `安装`。

如果发现插件作者没有填写 `requirements.txt` 文件，请在插件仓库提交 Issue，提醒作者补充。


## OneBot v11 实现端连接相关

### 我明明按照文档的步骤做了，为什么协议实现端连不上 LKMBot？

1. 如果你两个**全都**是使用 Docker 部署，请尝试在终端运行：

```bash
sudo docker network create newnet           # 创建新网络
sudo docker network connect newnet bot
sudo docker network connect newnet onebot11inst   # 让两个容器连到一起
sudo docker restart bot
sudo docker restart onebot11inst                  # 重启容器
```

运行无报错则回到协议实现端的 WebUI，网络配置中，将你之前填写的 `ws://127.0.0.1:6199/ws` 修改为 `ws://bot:6199/ws`。

2. 如果只有协议实现端是 Docker 部署，请将其 WebUI 网络配置中的 `ws://127.0.0.1:6199/ws` 修改为 `ws://宿主机IP:6199/ws`（宿主机 IP 请自行搜索如何查看）。
3. 如果都不是 Docker 部署，则请将协议实现端 WebUI 网络配置中的 `ws://127.0.0.1:6199/ws` 修改为 `ws://localhost:6199/ws` 或 `ws://127.0.0.1:6199/ws`。
