# 祖谱 · 家族族谱（Web 推广站）

族谱软件的网页版：内置一份**所有人可看、谁都不能改**的公共族谱，注册用户可以建自己的
家族族谱，并配有一个桌面版的下载页。有桌面版（Tauri，数据存在本机）和网页版两端，
CSV 模板互通，族谱可以自由搬家。

## 功能

| 模块 | 说明 |
| --- | --- |
| 公共族谱 | 内置《红楼梦》贾氏家族 30 人 / 5 代，只读浏览，含配偶与关系标签 |
| 个人族谱 | 注册后创建自己的族谱：成员增删改、父母/配偶关系、关系标签、代数自动计算 |
| 族谱树 | 手绘 SVG 树：缩放（光标为锚点）、拖拽平移、点击看详情、一键导出 PNG |
| 成册导出 | 一套数据两种纸本版式：**传统牒记式**（按户分列，6 户一页）与**现代族谱书**（封面 → 目录 → 每人一页），A4 排版、可直接打印或存 PDF，也能下载独立 HTML |
| 数据互通 | CSV 导入/导出与桌面版完全同格式；另有 JSON 导出便于备份 |
| 下载页 | 自动聚合本地目录 / 腾讯云 COS / GitHub Releases 三个渠道的安装包 |
| 使用统计 | PV/UV、地域（离线 ip2region）、域名来源、注册/建谱/导入等业务事件 |

## 技术栈

Flask 3 + Jinja2 + Bootstrap 5（CDN）+ SQLite（WAL）。无前端构建步骤，
静态资源用 `?v=<mtime>` 做缓存击穿。

## 本地运行

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env        # 按需修改；至少改 SECRET_KEY
python3 src/app.py          # 默认 http://127.0.0.1:8099
```

首次启动会自动建库并导入公共族谱种子（`seeds/hongloujia_template.csv`）。
数据库与运行数据都在 `data/`，删掉 `data/genealogy.db` 即可重置。

> 端口说明：默认 **8099**。5060/5061 属于 SIP 端口，Chromium/Firefox 会直接报
> `ERR_UNSAFE_PORT` 打不开页面，所以刻意避开。

## 数据与目录

```
data/genealogy.db    业务库：用户 / 族谱 / 成员 / 关系 / 标签
data/stats.db        统计库：访问记录与业务事件
data/ip2region.xdb   离线 IP 地域库（11MB，启动时读入内存）
data/admin_key.txt   统计后台密钥（未设 ADMIN_STATS_KEY 时自动生成）
data/downloads/      桌面版安装包，放进去 /download 页自动列出
seeds/               公共族谱种子 CSV
scripts/             sync-releases.mjs：生成安装包快照
web/templates/       Jinja2 模板
web/static/          CSS / JS / 截图 / 二维码
web/static/releases.json  最新 Release 的安装包快照（GitHub 取数失败时的兜底）
var/github-release.json   上次成功取到的 GitHub Release（运行时缓存，可删）
deploy/              gunicorn、systemd、nginx 配置
```

## 使用统计后台

访问 `/admin/stats?key=<密钥>`：

- 密钥优先取环境变量 `ADMIN_STATS_KEY`，未设则读取 `data/admin_key.txt`（首次启动自动生成）。
- 密钥不对或没带参数一律返回 **404**，不暴露这个页面的存在。
- 访问成功后会在浏览器写一年期的 `admin_key` cookie，之后直接开 `/admin/stats` 即可。

统计口径：

- **PV/UV**：PV 为页面浏览数；UV 按访客 cookie（`vid`，一年有效）去重。
- **地域**：`ip2region` 离线解析，内网/本机 IP 统一记为「内网/本地」。
- **域名来源**：按请求的 Host 聚合，多域名部署时能看出各站流量。
- **业务事件**：注册、建谱、导入成员、增删成员、新增关系、成册导出，含操作账号与对象族谱；
  其中「建谱用户」按**账号**去重（不是按访客 cookie），与「累计建成族谱」口径一致。

反向代理部署时务必透传 `X-Real-IP` / `X-Forwarded-For`，否则所有访客都会显示成
`127.0.0.1`（见 `deploy/zupu.conf`）。

## 下载页的三个渠道

安装包的主分发地是 GitHub Releases（公开仓库 `mugbya/genealogy-tree`），
本地目录与腾讯云 COS 是可选镜像，页面把三个渠道合并成一份清单：

1. **GitHub Releases**：`GITHUB_REPO_URL`（默认指向本项目桌面版仓库），
   可写仓库主页、`.git` 地址或 `owner/name`。页面在**服务端**读取最新 Release
   的 dmg / exe / msi，下载按钮直连 GitHub 资产地址。
2. **本地目录**：把安装包放进 `data/downloads/`，`/download` 立刻列出，
   下载走本站（国内访问比 GitHub 快）。
3. **腾讯云 COS**：设 `COS_DOWNLOAD_BASE`（桶需允许匿名列举），下载直连 CDN。

### 为什么不让浏览器直连 GitHub API

匿名调用 `api.github.com` 是每 IP 每小时 60 次，公共出口 IP 经常早就被刷成
403。所以 `/download` 页**全程只访问本站**，GitHub 取数发生在 Flask 进程里：

- 取数成功后内存缓存 10 分钟（`GITHUB_RELEASE_CACHE_SECONDS`），
  同时把结果写到 `var/github-release.json`；
- 失败后 2 分钟内不再重试（`GITHUB_RELEASE_RETRY_SECONDS`），不会让每个请求干等超时；
- API 不通时依次回退到磁盘缓存、仓库内快照 `web/static/releases.json`；
- 快照由 `.github/workflows/sync-releases.yml` 每 10 分钟生成并同步到服务器
  （`scripts/sync-releases.mjs`，取不到 API 时改用 `releases.atom` + 资产探测，
  不消耗配额）。发完新 Release 想立刻刷新可触发
  `repository_dispatch: release-published`，详见工作流文件头注释。

列表规则：按扩展名识别平台（`.msi/.exe`→Windows、`.dmg/.pkg`→macOS、
`.AppImage/.deb/.rpm/.tar.gz`→Linux），每个「平台 + 架构 + 安装方式」只留**版本号最高**
的一份（解析不出文件名里的版本时才退回按时间比较），所以 macOS 的 dmg、Windows 的
exe 与 msi、Linux 的 AppImage 与 deb 都会各自保留。同版本同时存在时本地镜像优先。
Tauri 自动更新用的 `.nsis.zip` / `.msi.zip` / `.app.tar.gz` / `.sig` / `latest.json`
不会列出。

页面按「先替用户选好，再让他改」组织：首屏一个大按钮，服务端按 UA 猜出系统
（手机/平板没有对应安装包，改推网页版），JS 再用 `navigator.userAgentData`
校正架构：服务端默认给 macOS x64（ARM 包在 Intel Mac 上打不开，反过来 Rosetta 能跑），
支持 UA-CH 的浏览器再把 Apple Silicon 访客换成原生 arm64 包；猜错点「不是这个系统？」
就落到按系统分组的三栏。要精确文件名的话，底部「全部安装包」折叠区列出原始清单，
每条都标了来源（GitHub / 本地镜像 / COS 镜像）。

### macOS 装完要执行一条命令

安装包没有 Apple 公证，首次打开会提示「已损坏」或「无法验证开发者」。
下载页在 macOS 有包时展示这条命令（带一键复制，命令来自 `MAC_INSTALL_COMMAND`）：

```bash
sudo xattr -cr /Applications/genealogy.app
```

app 路径可用环境变量 `MAC_APP_PATH` 改（默认 `/Applications/genealogy.app`）。

## 族谱数据模型

```
trees            族谱（owner_user_id 为 NULL 且 is_public=1 即公共只读谱）
members          成员（含字辈 generation_word、代数 generation）
member_relations 关系（from=子女 → to=父亲/母亲；配偶只存一条）
relation_tags    关系标签（续弦、收养、嫡出庶出、烈士老兵…，每个带颜色）
```

两个容易混淆的概念：

- **代数 `generation`**：由关系**自动算**。根成员为 1，子女 = 父母代数 + 1；
  入赘/招夫养子只从配偶继承，不从父母递增。任何成员变动后都会重算。
- **字辈 `generation_word`**：家族排辈用的字（德、守、明…），是**手填元数据**，
  不参与代数计算，也不会被自动改写。

## 成册导出（打印 / 存 PDF）

族谱页右上角有一个独立的 **「成册导出」** 按钮（不再藏在导入导出菜单里），
首页公共族谱卡片下也有「把这份谱排成书看看」的直接入口，访客不用注册即可预览。
也可以直接访问 `/tree/<id>/book`。两种版式共用同一份数据，只需选一种：

| 版式 | 排版 | 适合 |
| --- | --- | --- |
| 传统牒记式 `?style=traditional` | A4 双线边框、四角装饰；按「户」分列（户主 + 配偶 + 子女），每页 6 户，代际标「第壹代」、页码用中文数字 | 印成谱牒、按房支翻阅 |
| 现代族谱书 `?style=modern` | 封面（圆形「谱」徽章）→ 目录（按代分组）→ 每位族人一页（生卒、籍贯、职业、家族关系、生平、事迹） | 印刷成书、一人一页存档 |

导出与打印：

- 页面上的「打印 / 存 PDF」直接调浏览器打印，选「另存为 PDF」即可得到 PDF。
  打印时工具栏、导航、页脚全部隐藏，**一页纸正好一页 A4**，不会多出空白页。
- 「下载 HTML」得到把 CSS 内联进去的单文件（`/tree/<id>/book.html`），
  拷到任何机器、断网也能双击打开后 Ctrl/Cmd+P 打印。
- 分册：牒记式可把族谱按户切成若干册（默认 6 户一册），
  用页头的下拉切换，或访问 `?style=traditional&volume=2`；
  现代版可按代分册 `?style=modern&volume=3`。

打印建议：A4、边距「默认」、勾选「背景图形」（否则边框与纸色会被省掉）。

## CSV 互通

表头与桌面版一致：

```
姓名,姓氏,字辈,性别,排序,出生日期,逝世日期,是否离世,籍贯,职业,
父亲,母亲,配偶,是否入赘,是否招夫养子,生平简介,突出事迹
```

- 性别认 `男/女`（桌面版格式）以及 `male/female/m/f`。
- 父亲/母亲/配偶按**姓名**匹配，支持 `,` `，` `、` `;` `；` 分隔多个。
- 导入是「先建全部成员，再统一连关系」，所以表格里父子顺序颠倒也能正确导入。
- 可选「覆盖导入」：先清空该谱的关系与成员，再导入全新数据。

## 生产部署

```bash
# 1. 代码与依赖
sudo mkdir -p /opt/genealogy-web && sudo chown $USER /opt/genealogy-web
# 把仓库内容放到 /opt/genealogy-web，然后：
cd /opt/genealogy-web
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# 2. 配置
cp .env.example .env
#   至少设置：SECRET_KEY、FLASK_DEBUG=0、ADMIN_STATS_KEY
#   GITHUB_REPO_URL 默认已指向 mugbya/genealogy-tree；COS_DOWNLOAD_BASE 按需设置

# 3. 先手工跑一次，确认能建库、能打开页面
.venv/bin/gunicorn -c deploy/gunicorn.conf.py src.wsgi:app

# 4. systemd
sudo cp deploy/zupu.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now zupu
sudo systemctl status zupu
journalctl -u zupu -f

# 5. nginx + HTTPS（zupu.conf 里 HTTP 与 HTTPS 都在同一份文件）
# CentOS / RHEL / 阿里云 Linux：
sudo cp deploy/zupu.conf /etc/nginx/conf.d/zupu.conf
# Debian / Ubuntu 则放到 sites-available/zupu.conf 并软链到 sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d zupu.mugbya.com
```

注意事项：

- `data/` 与 `var/` 必须对运行用户（示例里是 `www-data`）可写，
  systemd 单元已用 `ReadWritePaths` 显式放开这两个目录。
- 迁移机器时，把 `data/` 整个目录带走即可（数据库 + 统计 + 密钥 + 安装包）。
- SQLite 单机足够；如果以后要多机，再考虑把业务库换成 PostgreSQL。

## 备份

```bash
# 业务库与统计库都用 WAL，直接拷 .db 可能丢最后几笔，用 sqlite3 的在线备份：
sqlite3 data/genealogy.db ".backup '/backup/genealogy-$(date +%F).db'"
sqlite3 data/stats.db    ".backup '/backup/stats-$(date +%F).db'"
```

## 许可证

私有项目，未授权请勿分发。
