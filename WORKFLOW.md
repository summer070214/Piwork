# 树莓派用 RGx00U / RM500U 上传文字和图片

树莓派经 USB AT 串口控制模组。模组建立蜂窝 TCP 连接，把 HTTP POST 发给网站。网站写入 SQLite，再把 JSON 回执发回树莓派。

## 1. 启动网站接收端

在网站服务器上放置 **receiver.py**，需要 Python 3。以下是 Linux 服务器命令。

```bash
export UPLOAD_PASSWORD='换成专用测试密码'
python3 receiver.py --bind 127.0.0.1 --port 8080
```

如果沿用 AT.py 里测试过的 TCP 内网穿透地址，把该公网 TCP 端口转发到运行接收端的 **127.0.0.1:8080**。转发程序与接收端不在同一台机器时，把接收端绑定到转发程序能访问的内网 IP，并调整转发目标。若目标转发的是公网 HTTP 反向代理，应保留 **/upload**、请求体和 Authorization 头，并让回执携带 Content-Length。

在电脑浏览器打开 **http://你的公网域名:端口/**，用户名填 **pi**，密码填同一个 UPLOAD_PASSWORD。首页返回最近 50 条记录。把回执里的 **view_path** 拼到同一个域名和端口后面，即可查看文字或图片。

这个示例的模组链路使用明文 HTTP，图片、文字和 Basic 凭据都以可读取的形式经过网络。请在受控链路上用测试数据和专用密码联调。生产 HTTPS 需配置模组的 TLS/HTTP(S) 对应指令。

## 2. 在树莓派发送

将 **send_at.py** 复制到树莓派。把下面的 AT 口和 URL 换成你已跑通的串口、域名和端口。若 PDP 1 已激活，脚本直接复用它。否则按 **--apn** 激活，默认沿用原脚本的 **UNINET**。请先结束占用同一 AT 口的旧脚本。

```bash
sudo apt install -y python3-serial
export UPLOAD_PASSWORD='与接收端一致的测试密码'
AT_PORT=/dev/ttyUSB2
UPLOAD_URL=http://你的公网域名:端口/upload

python3 send_at.py --port "$AT_PORT" --url "$UPLOAD_URL" \
  --text '你好，我是树莓派' --feedback text-feedback.json --verbose

python3 send_at.py --port "$AT_PORT" --url "$UPLOAD_URL" \
  --image photo.jpg --feedback image-feedback.json --verbose
```

文字按 UTF-8 发送，上限 8192 字节。JPG、PNG 直接发送原始字节，上限 2 MiB。可先试小图，每次发送会覆盖同名回执文件。启用 **--verbose** 后会打印 AT 指令和模块响应。普通用户若打开串口时遇到权限错误，检查设备所属组及当前用户组。

## 3. AT 工作流程

| 顺序 | 指令或动作 | 成功依据 |
| --- | --- | --- |
| 1 | 打开已验证的串口，执行 AT、ATE0 | 收到 OK |
| 2 | 查询 AT+QIACT?。PDP 1 未激活时执行 AT+QICSGP、AT+QIACT=1 | PDP 上下文就绪 |
| 3 | 执行 AT+QIOPEN=1,0,"TCP","域名",端口,0,0 | 分别收到 OK 和 +QIOPEN: 0,0 |
| 4 | 对 HTTP 请求头及正文按最多 512 字节一块执行 AT+QISEND=0,长度 | 每块等到 > 后写入精确字节数，再等 SEND OK |
| 5 | 循环执行 AT+QIRD=0,1500 | 按 +QIRD 报出的长度读取原始字节，拼出 HTTP 状态和 Content-Length 指定的响应体 |
| 6 | 用 AT+QICLOSE=0 关闭 TCP，再写入本地 JSON 回执 | HTTP 2xx 且 JSON ok 为 true 时，脚本退出码为 0。示例站点在数据库提交后返回 HTTP 201 |

**SEND OK** 表示模组完成该次发送操作。用本地 JSON 的 **ok**、**http_status**、**response.id** 和 **response.view_path** 确认网站已保存。失败时查看 **error** 和网站日志。若发送后回执超时，网站可能已经写入，先查接收记录再手动重发。此示例每次成功上传会产生一条新记录。

## 4. 使用已有网站 API

示例假定你能部署 **receiver.py**，或已有网站提供同样的接口。**POST /upload** 接收纯 UTF-8、JPEG 或 PNG 作为原始请求体，返回带 Content-Length 的 JSON。原 AT.py 里“JSON 行 + 原始字节”的消息格式用于自定义 TCP 接收端。这里改成了 HTTP，URL 应指向网站上传接口。如果你的现有 API 使用 multipart/form-data、其他鉴权方式或 HTTPS，需要按该 API 调整 HTTP 封装和模组连接指令。

参考 [Quectel RGx00U & RM500U TCP/IP Application Note](https://quectel.com/content/uploads/2024/04/Quectel_RGx00URM500U_Series_TCPIP_Application_Note_V1.0.pdf)，见 §2.3.5、§2.3.9、§2.3.11 和 §3.2。
