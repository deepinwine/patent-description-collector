> 已有 B 机数据库且遇到大量 404：先看 [v1.1.0 修复与补抓说明](RECOVER_B.md)，不要重新初始化。

# 交给另一台电脑的执行指令

请使用 deepinwine/patent-description-collector 私有仓库，执行 B 分片。

1. 克隆仓库，安装 Python 3.10+，建立虚拟环境，安装 requirements.txt。
2. 不改变 data/manifest.json、data/master.csv、data/tasks/B.txt。该分片已经按总表后半倒序排列，21,012 件。
3. 执行 `python -m patent_collector init --workspace work-B`，核对导入 42,024 件元数据。
4. 执行 `python -m patent_collector run --task B --workspace work-B --limit 5`，检查实际请求为 B 清单开头、公开号一致、正文非空和入库成功。
5. 用 `python -m patent_collector run --task B --workspace work-B` 持续采集。不要运行 A 分片，不要另写第二个并行采集器，不要把说明书逐件交给模型再保存。
6. 数据保存在 work-B/patents.sqlite3，网页在 work-B/html，进度在 work-B/progress.json。遇网络限制使用程序自带暂停与有限重试，不删除断点。
7. 若停止，保留所有文件，恢复时重复同一个 B 命令。停止文件 STOP 存在时先移走。
8. 完成后报告 task_complete、task_remaining、failures.csv 的原因分布；不要把任务遍历完成说成全文全部取得。
9. 停止采集后完整打包 work-B，再交回合并。不要只交公开号清单，也不要将运行数据库和正文推送到 GitHub。

本机 A 分片正在采集。当前仓库已包含五份原始 Excel 和单文件全字段压缩总表，不需要重新导出智慧芽数据。
