# 使用 Docker 部署 LKMBot

> [!WARNING]
> 通过 Docker 可以方便地将 LKMBot 部署到 Windows, Mac, Linux 上。
>
> 以下教程默认您的环境已安装 Docker。如果没有安装，请参考 [Docker 官方文档](https://docs.docker.com/get-docker/) 进行安装。

## 通过 Docker Compose 部署

::: details 只部署 LKMBot（通用方式）

首先，需要 Clone LKMBot 仓库到本地：

```bash
git clone https://github.com/AstrBotDevs/AstrBot
cd LKMBot
```

然后，运行 Compose：

```bash
sudo docker compose up -d
```

> [!TIP]
> 如果您的网络环境在中国大陆境内，上述命令将无法正常拉取。您可能需要修改 compose.yml 文件，将其中的 `image: soulter/bot:latest` 替换为 `image: m.daocloud.io/docker.io/soulter/bot:latest`。
:::

::: details 带 Agent 沙盒环境的部署

支持原生的 Python 代码执行、Shell 代码执行等功能。

部署方式如下：

```bash
git clone https://github.com/AstrBotDevs/AstrBot
cd LKMBot
# 修改 compose-with-shipyard.yml 文件中的环境变量配置，例如 Shipyard 的 access token 等
docker compose -f compose-with-shipyard.yml up -d
docker pull soulter/shipyard-ship:latest
```

配置和使用详见 [Agent 沙盒环境](../../use/bot-agent-sandbox.md) 文档。
:::

## 通过 Docker 部署

```bash
mkdir bot
cd bot
sudo docker run -itd -p 6185:6185 -p 6199:6199 -v $PWD/data:/AstrBot/data -v /etc/localtime:/etc/localtime:ro -v /etc/timezone:/etc/timezone:ro --name bot soulter/bot:latest
```

> [!TIP]
> 如果您的网络环境在中国大陆境内，上述命令将无法正常拉取。请使用以下命令拉取镜像：
>
> ```bash
> sudo docker run -itd -p 6185:6185 -p 6199:6199 -v $PWD/data:/AstrBot/data -v /etc/localtime:/etc/localtime:ro -v /etc/timezone:/etc/timezone:ro --name bot m.daocloud.io/docker.io/soulter/bot:latest
> ```
>
> (感谢 DaoCloud ❤️)
> 
> Windows 下不需要加 sudo，下同
>
Windows 同步 Host Time（需要WSL2）

```
-v \\wsl.localhost\(your-wsl-os)\etc\timezone:/etc/timezone:ro
-v \\wsl.localhost\(your-wsl-os)\etc\localtime:/etc/localtime:ro
```

通过以下命令查看 LKMBot 的日志：

```bash
sudo docker logs -f bot
```

## 通过 Windows Docker Desktop 部署

### 使用`Windows CMD`

`TZ` 的值请设置为 **IANA 时区标准格式**（地区/城市），例如中国为 `Asia/Shanghai`

```bash
docker run -itd -p 6185:6185 -p 6199:6199 -e TZ=Asia/Shanghai -v "%cd%\data:/AstrBot/data" --name bot soulter/bot:latest
```
> [!TIP]
> 如果您的网络环境在中国大陆境内，上述命令将无法正常拉取。请使用以下命令拉取镜像：
>
> ```bash
> docker run -itd -p 6185:6185 -p 6199:6199 -e TZ=Asia/Shanghai -v "%cd%\data:/AstrBot/data" --name bot m.daocloud.io/docker.io/soulter/bot:latest
> ```
>
> (感谢 DaoCloud ❤️)
> 
### 使用`PowerShell`

`TZ` 的值请设置为 **IANA 时区标准格式**（地区/城市），例如中国为 `Asia/Shanghai`

```powershell
docker run -itd -p 6185:6185 -p 6199:6199 -e TZ=Asia/Shanghai -v "${PWD}\data:/AstrBot/data" --name bot soulter/bot:latest
```
> [!TIP]
> 如果您的网络环境在中国大陆境内，上述命令将无法正常拉取。请使用以下命令拉取镜像：
>
> ```powershell
> docker run -itd -p 6185:6185 -p 6199:6199 -e TZ=Asia/Shanghai -v "${PWD}\data:/AstrBot/data" --name bot m.daocloud.io/docker.io/soulter/bot:latest
> ```
>
> (感谢 DaoCloud ❤️)
> 



## 🎉 大功告成

如果一切顺利，你会看到 LKMBot 打印出的日志。

如果没有报错，你会看到一条日志显示类似 `🌈 管理面板已启动，可访问` 并附带了几条链接。打开其中一个链接即可访问 LKMBot 管理面板。

> [!TIP]
> 由于 Docker 隔离了网络环境，所以不能使用 `localhost` 访问管理面板。
>
> 首次登录请使用启动日志中打印的随机初始密码（用户名通常为 `bot`）。登录后请立即修改密码。
>
> 如果部署在云服务器上，需要在相应厂商控制台里放行对应端口。

接下来，你需要部署任何一个消息平台，才能够实现在消息平台上使用 LKMBot。

## 重置 Dashboard 密码

如果忘记了 Dashboard 密码，可以通过容器内置的 LKMBot CLI 重置：

```bash
sudo docker exec -it bot bot password
```

其中第一个 `bot` 是容器名，如果你的容器名不同，请相应替换（可通过 `sudo docker ps` 查看容器名）。

按提示输入新密码即可。如需同时修改用户名：

```bash
sudo docker exec -it bot bot password --username <新用户名>
```

> [!TIP]
> 修改后需要重启容器才能生效：`sudo docker restart bot`。

## 在 Docker 中配置 HTTP 代理

LKMBot 的 HTTP 代理在 WebUI：`设置 → 网络 → 代理与依赖源 → HTTP 代理`。填写的地址由 **LKMBot 容器内部**访问，因此 `http://127.0.0.1:7890` 会连到 LKMBot 容器自己，而不是宿主机或其他容器。

代理跑在宿主机、或另一个容器并把端口映射到宿主机时：

- Mac / Windows（Docker Desktop）：`http://host.docker.internal:7890`
- Linux：`http://172.17.0.1:7890`（把 `172.17.0.1` 换成本机 docker0 网关）

LKMBot 与代理在同一 Docker 网络时，用容器名，例如 `http://clash:7890`。

Clash 一类软件常见 HTTP `7890`、SOCKS `7891`，按实际协议写 `http://` 或 `socks5://`。请确认代理端口已映射到宿主机，且不是只绑在 `127.0.0.1`（写成 `127.0.0.1:7890:7890` 时，其他容器从网关进不去）。
