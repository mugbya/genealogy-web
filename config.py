"""集中配置 —— 所有可调参数都在这一个文件里，改这里即可，无需翻业务代码。

部分参数支持环境变量覆盖（本地调试/容器化时不用改代码），
未列出环境变量的参数直接改本文件的值。
"""
import os

# 仓库根目录（config.py 所在目录），运行时目录均以它为基准
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv(path):
    """把 .env 里的 KEY=VALUE 灌进环境变量（真实环境变量优先，不覆盖）。

    不引入 python-dotenv 依赖：只支持 KEY=VALUE 与 # 注释行，值两侧成对
    的单/双引号会剥掉。.env 被 .gitignore 忽略，本机与生产各自的私密
    配置（如 COS 桶地址、管理密钥）写在这个文件里。
    """
    try:
        with open(path, encoding='utf-8') as fp:
            lines = fp.readlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, _, value = line.partition('=')
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '\'"':
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv(os.path.join(BASE_DIR, '.env'))

# ---------------------------------------------------------------------------
# Web 服务
# ---------------------------------------------------------------------------
HOST = os.environ.get('FLASK_HOST', '0.0.0.0')
# 8099 在 Chromium/Firefox 的安全端口白名单内（5060/5061 属 SIP 端口，
# 浏览器会直接报 ERR_UNSAFE_PORT，本地调试时打不开页面）
PORT = int(os.environ.get('FLASK_PORT', '8099'))
# 本地 python src/app.py 调试默认开；systemd 部署设 FLASK_DEBUG=0 走生产模式
DEBUG = os.environ.get('FLASK_DEBUG', '1') == '1'

# 会话签名密钥：生产环境务必设 SECRET_KEY，否则每次重启都会让所有人掉线
SECRET_KEY = os.environ.get('SECRET_KEY', 'genealogy-web-dev-only-change-me')
SESSION_COOKIE_NAME = 'zupu_session'
# 登录态有效期（秒）：默认 14 天
SESSION_LIFETIME = int(os.environ.get('SESSION_LIFETIME', str(14 * 86400)))

# ---------------------------------------------------------------------------
# 站点信息（落地页 / 页脚 / 下载页共用）
# ---------------------------------------------------------------------------
SITE_NAME = os.environ.get('SITE_NAME', '祖谱')
SITE_TITLE = '祖谱 · 家族族谱'
SITE_SUBTITLE = '记录家族血脉，传承先人故事'
SITE_DESC = ('祖谱是一款本地优先的家族族谱软件：桌面版数据存在自己电脑里，'
             '网页版用于在线浏览与体验。支持成员档案、夫妻父母子女关系、'
             '关系标签、族谱树绘制与图片导出。')

# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------
DATA_DIR = os.path.join(BASE_DIR, 'data')      # 持久数据（不被自动清理）
RUNTIME_DIR = os.path.join(BASE_DIR, 'var')    # 易失运行时数据

# 桌面版安装包下载目录：放进去 /download 页面自动列出
DOWNLOADS_DIR = os.path.join(DATA_DIR, 'downloads')
# 用户上传的成员照片（网页版可选功能，第一版不启用上传，仅保留目录）
UPLOAD_FOLDER = os.path.join(RUNTIME_DIR, 'uploads')

# 公共族谱种子数据（CSV），首次启动自动导入为只读公共谱
SEED_PUBLIC_TREE_CSV = os.path.join(BASE_DIR, 'seeds', 'hongloujia_template.csv')
SEED_PUBLIC_TREE_NAME = os.environ.get(
    'SEED_PUBLIC_TREE_NAME', '红楼梦 · 贾氏家族')
SEED_PUBLIC_TREE_SURNAME = '贾'

# 腾讯云 COS 下载源（可选）。配置后 /download 页会自动列出 COS 桶里的安装包，
# 下载直连 COS/CDN 不占用本机带宽。要求桶允许匿名列举（公有读权限）。
COS_DOWNLOAD_BASE = os.environ.get('COS_DOWNLOAD_BASE', '')
COS_LIST_CACHE_SECONDS = 60

# GitHub Releases 下载渠道：桌面版安装包的主要分发地（公开仓库，无需登录）。
# 可以写仓库主页（https://github.com/owner/name）、.git 地址或 owner/name。
# 页面在服务端取数：成功后缓存 10 分钟，失败后 2 分钟内不再重试；
# 拿不到 API 时依次回退 var/github-release.json 与 web/static/releases.json。
GITHUB_REPO_URL = os.environ.get(
    'GITHUB_REPO_URL', 'https://github.com/mugbya/genealogy-tree')
GITHUB_RELEASE_CACHE_SECONDS = 600
GITHUB_RELEASE_RETRY_SECONDS = 120

# macOS 安装包未做 Apple 公证：装好后需要清除 Gatekeeper 隔离属性，
# 下载页会把这条命令显示出来（用户可以一键复制）。
MAC_APP_PATH = os.environ.get('MAC_APP_PATH', '/Applications/genealogy.app')
MAC_INSTALL_COMMAND = 'sudo xattr -cr ' + MAC_APP_PATH

# ---------------------------------------------------------------------------
# 上传限制
# ---------------------------------------------------------------------------
MAX_CONTENT_LENGTH = 20 * 1024 * 1024  # 单次上传上限：20MB（CSV 导入足够）

# ---------------------------------------------------------------------------
# 业务限制
# ---------------------------------------------------------------------------
# 每个用户可创建的族谱数量上限（公共谱不计）
MAX_TREES_PER_USER = 10
# 单个族谱成员数量上限（防止误导入超大文件拖慢页面）
MAX_MEMBERS_PER_TREE = 5000
# 用户名/密码规则
USERNAME_MIN_LEN = 3
USERNAME_MAX_LEN = 32
PASSWORD_MIN_LEN = 6

# ---------------------------------------------------------------------------
# 访问统计（src/stats.py）
# ---------------------------------------------------------------------------
DB_PATH = os.path.join(DATA_DIR, 'stats.db')
ADMIN_KEY_PATH = os.path.join(DATA_DIR, 'admin_key.txt')
XDB_PATH = os.path.join(DATA_DIR, 'ip2region.xdb')

# ---------------------------------------------------------------------------
# 业务数据库（src/db.py）
# ---------------------------------------------------------------------------
GENEALOGY_DB_PATH = os.path.join(DATA_DIR, 'genealogy.db')
