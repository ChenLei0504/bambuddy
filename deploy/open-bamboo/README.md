# Open Bamboo 云端监控预览

适用于 Linux ARM64 和中国大陆账号。使用 Open Bamboo v0.2.78 连接云端 MQTT。monitor 只读，没有对外端口，不会发送打印、暂停或换盘任务。

## 香橙派验证

在香橙派上进入源码或测试包根目录，使用 root 执行。确认 /root/.local/share/plate-queue-cn-probe 是此前验证成功的登录目录。不要上传这个目录或复制到 Git。仅在首次准备时执行第一行。

    sh deploy/open-bamboo/prepare.sh
    docker compose -f deploy/open-bamboo/compose.yaml up -d --build monitor
    docker compose -f deploy/open-bamboo/compose.yaml logs --tail 25 -f monitor

首次构建需要访问 Docker Hub、Debian 和 GitHub Releases。镜像构建会检查联网库的 SHA-256、ARM64 架构与导出符号。测试包不包含登录信息或联网库。

例如 mqtt=True bound=5 fresh=3 表示已建立 MQTT 连接，账号绑定 5 台，近 15 秒有 3 台在线设备上报。离线或无新报文的打印机不计入 fresh。健康检查只表示监控循环在更新，不能证明已收到打印机报文。按 Ctrl+C 退出日志。可单独停止测试。

    docker compose -f deploy/open-bamboo/compose.yaml stop monitor

## 可选的 Bambuddy 网页

需要完整 cloud 分支源码。小测试包仅支持 monitor。网页容器使用独立数据卷，默认只监听香橙派回环地址 8001。

    docker compose -f deploy/open-bamboo/compose.yaml --profile web up -d --build web

从电脑执行 ssh -N -L 8001:127.0.0.1:8001 root@香橙派地址，再打开 http://127.0.0.1:8001 。在 Profiles → Bambu Cloud 登录同一中国大陆账号，展开云端打印机，点击刷新读取新快照。每次读取按当前账号绑定设备过滤，过期数据自动隐藏。网页与监控服务各自维护会话，网页退出不会注销监控服务。停用时先停止 monitor，妥善保管 /opt/bambuddy-cloud/private 中的会话副本。不要把这个目录挂载给网页容器。

离线测试可在仓库根目录运行 python -B deploy/open-bamboo/test_monitor.py 。

## 导入与排队预览

在网页的云端打印机列表中点“添加打印机”。导入需要查看和创建打印机权限，设备会进入当前 Bambuddy 实例的共享打印机列表。服务器重新核对账号绑定，只保存名称、型号、序列号和连接类型，不写入局域网访问码。已有相同序列号时保留原配置。

从文件管理或归档打开打印窗口，选择具体的 Open Bamboo 设备。云端任务使用原队列表，强制暂存，不能启动。不会参与自动按型号派单，也不会与局域网设备混选。当前监控服务仅提供状态，不支持发送。请勿将网页中的“已添加”当作打印已启动。
