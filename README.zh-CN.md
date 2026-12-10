# Quarry

Quarry 是你和 AI 助手共用的数据库工作台。把常用的 SQL 存进工作区，就能在浏览器里查看结果、用脚本生成报表，或让 AI 助手按名称运行同一条查询。

[![主分支 CI 状态](https://github.com/yiminspace/quarry/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/yiminspace/quarry/actions/workflows/ci.yml?query=branch%3Amain+event%3Apush)
[![GUI 测试矩阵](https://img.shields.io/badge/tests-GUI%20matrix-blue)](TESTING.md#gui-feature-matrix)
[![下载 macOS 和 Linux 安装包](https://img.shields.io/badge/downloads-macOS%20%7C%20Linux-blue)](https://github.com/yiminspace/quarry/releases/latest)
[![Rust 原生程序](https://img.shields.io/badge/Rust-native-b7410e)](Cargo.toml)
[![MIT 许可证](https://img.shields.io/badge/license-MIT-green)](LICENSE)

[官网](https://yiminspace.github.io/quarry/zh.html) · [快速开始](#quickstart) · [自托管指南](docs/hosting.zh-CN.md) · [English](README.md)

<picture>
  <source media="(prefers-color-scheme: light)" srcset="site/assets/gui-zh-light.png">
  <img src="site/assets/gui-zh-dark.png" alt="Quarry 工作台在 shop 数据库（含 local / dev / prod 多环境胶囊）上执行 recent_orders 查询，展示多类型着色结果表">
</picture>

<a id="quickstart"></a>

## 用 SQLite 统计待处理订单

**安装 Quarry**。原生二进制目前支持 Apple Silicon（`arm64`）macOS，浏览器工作台和数据库驱动都内置在可执行文件中。

```sh
curl -fsSL https://yiminspace.github.io/quarry/install.sh | sh
```

安装脚本会将 `qy` 放入 `~/.local/bin`。如果终端找不到命令，把这个目录加入 `PATH` 即可。系统要求、安装包校验和与更新方式见[安装指南](docs/install.md)。

**还有多少笔订单待处理？** 如果本机已安装 `sqlite3` 命令行工具，可以在临时工作区里创建三笔示例订单。

```sh
demo=$(mktemp -d)
sqlite3 "$demo/shop.db" <<'SQL'
CREATE TABLE orders(status TEXT);
INSERT INTO orders VALUES ('open'), ('shipped'), ('open');
SQL
qy --workspace "$demo" connections add shop --url sqlite:///shop.db
```

把查询命名为 `open_orders`，在 `shop` 上执行。

```sh
qy --workspace "$demo" save open_orders --db shop \
  --sql "SELECT COUNT(*) AS open_orders FROM orders WHERE status = 'open'"
qy --workspace "$demo" run open_orders
```

```json
[{"open_orders":2}]
```

两笔订单待处理。查询保存在工作区的 `queries/shop/open_orders.sql`。下次订单状态变化时，再运行 `open_orders` 就能得到最新的数量。

## 在其他入口复用这条查询

| 入口 | 操作 |
| --- | --- |
| 浏览器 | 运行 `qy --workspace "$demo" gui`，从已保存的查询中打开 `open_orders`，即可在编辑器中执行。你也可以请 SQL 助手提出修改，再自行审阅。 |
| 脚本 | 运行 `qy --workspace "$demo" run open_orders --format csv` 生成 CSV 报表。默认输出是写到标准输出的 JSON 行数组，脚本可以直接读取。 |
| AI Agent | 运行 `printf '%s\n' "$demo"` 查看工作区路径。在 MCP 客户端中配置命令 `qy` 和参数 `["--workspace", "/工作区的绝对路径", "mcp"]`，将路径替换为实际值。然后告诉 Agent：“用 Quarry 运行保存的查询 open_orders。” |

接入自己的数据库时，在 `connections.toml` 中定义连接。Quarry 支持 PostgreSQL、MySQL、SQLite 和 Redis，并提供实验性的 Amazon Neptune 支持。可以按开发、预发布和生产环境组织连接，也可以通过 provider 在同一工作台查看获准访问的云端数据库。[工作区示例](examples/workspace) · [云端数据库接入](docs/database-providers.md) · [数据库支持范围](COMPATIBILITY.md)

## 控制数据库访问

浏览器查询编辑器和 MCP 的 `run_saved_query` 工具都以只读方式执行查询。通过 CLI 写入需要显式传入 `--write`，标记为 `production = true` 的连接还需要生产写入确认。要让 Agent 通过 `exec_sql` 写入，需用 `--write` 启动 MCP 服务，再为当次调用传入 `write: true`。生产写入还需要 `confirm_prod: true`。[查询权限和结果上限](COMPATIBILITY.md)

团队可以通过 Docker 镜像部署只读网页工作台。数据库凭据保存在服务器，访问权限按数据库授予。登录可使用内置管理员，也可接入现有身份系统。[自托管指南](docs/hosting.zh-CN.md)

## 开发与扩展

先构建前端资源，再编译内嵌这些资源的 Rust 可执行文件。

```sh
npm --prefix web ci && npm --prefix web run build
cargo build --release --locked -p quarry-cli
cargo test --workspace --all-targets --locked
```

<details>
<summary>在本地开发浏览器工作台</summary>

在一个终端运行 `qy gui --no-browser`，在另一个终端运行 `npm --prefix web run dev`。打开以 `/quarry/` 结尾的 Vite 地址。Vite 默认将 API 请求转发到 Rust 工作台的 8765 端口。工作台使用其他端口时，启动 Vite 时设置 `QUARRY_DEV_API_PORT` 即可。

运行 `qy gui stop` 可停止本机工作台。如果启动时指定了工作区、配置文件、主机或端口，停止时也传入相同参数。使用 `--port 0` 启动时，请传入启动时显示的实际端口。

</details>

[参与开发](CONTRIBUTING.md) · [GUI 功能矩阵](TESTING.md) · [Rust 嵌入示例](crates/quarry-service/examples/embedded_host.rs) · [MIT 许可证](LICENSE)
