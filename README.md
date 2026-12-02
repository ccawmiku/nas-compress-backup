# NAS Compress Backup

把 NAS 上的文件增量打包为加密 7z 归档，生成 PAR2 冗余，再通过 CloudDrive2 上传到百度网盘。应用在 FastAPI 后端运行任务调度，以 SQLite 记录备份状态，通过 React 网页管理任务和定位恢复所需的包。

## 部署与首次运行

1. 准备 Linux amd64 的 Docker Compose 主机，并在 CloudDrive2 中连接百度网盘。将备份输出的上级宿主机目录映射到 CloudDrive2 的 `/upload`。例如，仓库示例使用宿主机的 `/volume1/暂时上传`。
2. 下载 [compose.yaml](compose.yaml)，核对镜像标签、来源卷、工作目录和持久化卷。来源卷以只读方式挂载。按实际目录创建绑定挂载路径后执行：

   ```sh
   docker compose config --quiet
   docker compose up -d
   ```

3. 在局域网打开 `http://NAS-IP:19800`，设置管理密码。容器内端口为 `19880`。在设置页保存 CloudDrive2 地址、API 令牌和归档密码并测试连接。桥接网络中使用容器可访问的 CloudDrive2 地址，例如 NAS 的局域网地址及端口 `19798`。
4. 新建备份任务、选择来源和扫描。核对差异后点击“立即运行”，完成首轮备份。此后，每个任务可独立设定自动增量间隔和启停状态，夜间窗口由全局设置控制。

## 配置和持久化

| 配置 | 用途 |
| --- | --- |
| `NCB_ROOTS` | 可扫描的容器目录，以逗号分隔。示例允许 `/volume1,/volume2`。 |
| `NCB_DATA`、`NCB_WORK`、`NCB_OUT` | 容器内部状态、临时工作与待上传路径，默认分别为 `/data`、`/work`、`/output`。 |
| `NCB_HOST_DATA`、`NCB_HOST_WORK`、`NCB_HOST_OUT` | 界面显示和 CloudDrive2 路径映射所需的宿主机路径，随 Compose 挂载一起调整。 |
| `NCB_PACK_BYTES`、`NCB_MAX_UPLOAD_BYTES`、`NCB_GROUP_PACKS` | 打包阈值，默认分别为 3,700,000,000 字节、3,900,000,000 字节和每组 5 个包。 |

`/data` 保存 `state.sqlite3` 与 `secrets.json`，升级时沿用原卷以保留管理密码、任务和提交状态。对外接口隐藏令牌和密码。可以只读挂载私有 JSON 至 `/run/secrets/bootstrap.json`，用 `clouddrive_token`、`archive_password` 和 `bark_url` 补充尚未设置的值。已经产生归档的任务会锁定归档密码，恢复时需要保管原密码。

任务支持扫描、暂停、继续和取消。取消会保留已提交的归档。系统维护每个路径最后一次成功提交的副本，源文件删除后仍保留该副本。上传后核对远端对象数量与大小。归档、PAR2 与 SHA-256 校验用于本地打包或恢复，上传确认阶段不回读远端内容。

## 恢复文件

在“备份文件 → 查看位置”找到要恢复的文件分段。若组内缺少一个数据包，且其他成员和冗余仍完好，可在该组目录执行 `par2 repair recovery.par2`。

需要离线恢复时，在对应任务的 `catalog-a/` 和 `catalog-b/` 中选取代次最高的有效提交，按 `catalog-代次-ID.json` 核对索引对象的大小和 SHA-256，再解密 `current-index-代次-ID.7z`。旧归档可能使用 `catalog.json` 和 `current-index.7z`。索引记录各分段顺序与校验值。

```sh
python scripts/restore_file.py \
  --index /path/to/current-index.json \
  --archives /path/to/downloaded-task-directory \
  --path /original/source/file.mp4 \
  --output /path/to/new-destination/file.mp4 \
  --password-file /path/to/private-password-file
```

恢复脚本验证分段及整份文件的 SHA-256，并拒绝覆盖已有目标。管理员忘记密码时可在 NAS 本机运行 `docker compose exec nas-compress-backup python -m app.admin reset`，再通过内网页面设置密码。

## 开发与验证

CI 使用 Python 3.12、Node.js 24 以及 `7zz`、`par2`。建议在虚拟环境内安装 Python 依赖：

```sh
python -m pip install -r requirements-dev.txt
python scripts/generate_proto.py
python -m pytest -q
npm --prefix frontend ci
npm --prefix frontend run build
python scripts/benchmark_par2.py
python scripts/check_public.py
```

本地后端用 `uvicorn app.main:app --host 127.0.0.1 --port 19880` 启动。用 `NCB_DATA`、`NCB_WORK`、`NCB_OUT` 和 `NCB_ROOTS` 指向测试目录；`npm --prefix frontend run dev` 的 Vite 服务器会代理 `/api`。镜像构建和发布条件见 [GitHub Actions](.github/workflows/build.yml)。

许可证见 [LICENSE](LICENSE)。
