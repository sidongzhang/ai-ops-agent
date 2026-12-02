Docker 监控采集器

1. 在平台创建远程系统，再为该系统创建采集器，选择 Docker 监控包下载。
   包内 secrets/collector_key 已包含该采集器身份，不需要对方再创建采集器。
2. 在目标服务器完整解压，检查 .env 内 Docker 网络和固定 IP，须使用对方确认的值。
   模板预填本次65服务器提供的 svom65-net / 192.168.249.230；其他部署必须修改。
   网络须已存在，固定 IP 须未被占用，不要另建同名网络代替。
3. 在解压目录执行：
     chmod 700 secrets
     chmod 600 secrets/collector_key
     docker compose up -d --build
     docker compose logs --tail=50 collector
   首次构建需要联网下载基础镜像与依赖，这不是离线镜像包。
4. 平台显示采集器在线后，在平台登记并验证 Prometheus 及监控目标。
   本次65提供的Prometheus地址是 http://svom65-local-prometheus-1:9090。
   运行需要出站访问平台HTTPS/WSS，无需给采集器映射入站端口。

业务数据库：在平台“系统配置 → 数据库连接”添加、测试，Agent通过平台后端直接查询。
此Docker包不保存数据库密码或TLS私钥，也不负责执行业务数据库查询。

升级保留原密钥、.env和同一个状态数据卷，同一密钥不要同时启动两份。
不要复制Windows H1身份给65服务器，不要删除状态数据卷后当作同一个执行方继续使用。
