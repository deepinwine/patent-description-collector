# 超算采集 CN 历史专利

采集节点按任务清单下载说明书和权利要求，每个进程用 SQLite 保存当前分片断点。完成一片即交付 SQLite 和 SHA-256 回执。jacob 核对完整公开号和校验值，再用本机 BigQuery 快照生成 Parquet 与 DuckDB。

## 先验证计算节点

从实际运行采集的节点执行以下命令。记录 HTTP 响应和耗时。站点连接超时就先检查服务器网络。按上游允许的请求速率从两个槽位开始验证稳定吞吐。最多可配置 64 个槽位，每个串行采集，单进程间隔 5 秒。多个节点须使用同一个可读写的 scratch 目录，同一批任务保持槽位总数固定。任务内发现访问限制时通过共同的 PAUSED-access 标记停止。暂停退出后保留 SQLite 断点。

    curl -4 --connect-timeout 8 --max-time 15 -fso /dev/null https://patents.google.com/patent/CN100334722C/en
    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt

## jacob 划拨任务

将本机调度器切到仓库的 scripts/cn_local_worker.py，参数依次为工号、进程数、数据根目录。此版本会跳过已经划拨的分片。先停止本机采集进程并确认退出，再划拨，避免采集进程同时领取。划拨成功后可以恢复本机采集。下面编号为示例，实际须选择未启动的分片。

    ROOT=/mnt/backup/cn-semiconductor-full
    python -m patent_collector.hpc dispatch --root "$ROOT" --shards 1437-1438 --output "$ROOT/hpc-job-pilot"

安全传输任务目录 hpc-job-pilot 到计算节点。不要在 issue 或仓库提交凭据或任务数据。

## 超算执行和传输

    .venv/bin/python -m patent_collector.hpc run --job "$HOME/hpc-job-pilot" \
      --scratch "$HOME/patent-hpc-pilot/scratch" --slot 1 --slots 2 \
      --outbox "$HOME/patent-hpc-pilot/outbox"

第二个槽位传 --slot 2。按槽位重跑可从 SQLite 续跑。scratch 和 outbox 需同盘。一片完成即从 scratch 发布到 outbox，由 jacob 经 SSH 拉回。jacob 校验并导出成功后，可清理 outbox 对应分片，避免积压。配置了可访问 jacob 的专用 SSH 账号时，可将 --outbox 改为 --remote 已验证的SSH别名 --inbox /绝对路径/收件箱。自动推送在成功收到服务端文件发布确认后清理超算该片工作目录，失败时保留待传文件。先验明 SSH 主机指纹并准备已存在的收件箱。禁止把现有管理 SSH 密钥复制到计算节点。

## jacob 接收

拉取时先将一个结果分片的 patents.sqlite3 和 receipt.json 下载到收件箱的临时子目录，两个文件都到齐再把该目录改名为原分片名。SSH 推送模式自动完成这个步骤。以下命令校验后导出：

    ROOT=/mnt/backup/cn-semiconductor-full
    python -m patent_collector.hpc receive --root "$ROOT" --inbox "$ROOT/hpc-inbox" \
      --snapshot /mnt/backup/patents-public-data shard_1437

从本机汇总 DuckDB 的 patents 表核对分片结果。相同结果可以安全重验。若有缺件，回执保留完成状态与任务集合，验收时以实际 complete 状态计数。收回预留前先停下超算对应分片并核对在途文件。
