"""访问/使用统计 —— SQLite 存储 + ip2region 离线地域解析

沿用 rtp-stream-analyzer 的统计口径，按族谱站的业务改名：

- 访问（页面打开）：谁（cookie 去重）在什么时间、从哪个省市、看了哪个页面
- 注册：新账号创建成功记一次（带用户名、来源域名）
- 建谱：创建族谱记一次（带族谱名、成员规模在上传后另行统计）
- 上传/导入：CSV 导入成员记一次（带导入条数）
- 分析这一项对族谱站不存在，用「成员新增」事件替代

所有对外函数尽力而为：统计出错不能影响主业务，内部兜底吞异常。
"""
import os
import sys

# 与 src/app.py 相同的路径引导：仓库根目录（config.py）加入 sys.path
_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

import re
import sqlite3
import threading
import time
import uuid

from ip2region import searcher as xdb_searcher
from ip2region import util as xdb_util

import config

DATA_DIR = config.DATA_DIR
DB_PATH = config.DB_PATH
ADMIN_KEY_PATH = config.ADMIN_KEY_PATH
XDB_PATH = config.XDB_PATH

_visitor_cookie = 'vid'      # 访客去重 cookie（一年有效）
_admin_cookie = 'admin_key'  # 管理页校验通过后种的免登录 cookie

# xdb 全量载入内存（约 11MB，查询零 IO），进程内只建一次
_xdb_lock = threading.Lock()
_xdb_buffer = None


def _load_xdb():
    global _xdb_buffer
    if _xdb_buffer is None:
        with _xdb_lock:
            if _xdb_buffer is None and os.path.isfile(XDB_PATH):
                _xdb_buffer = xdb_util.load_content_from_file(XDB_PATH)
    return _xdb_buffer


def client_ip(request):
    """访客真实 IP：Nginx 反代已把原地址写入 X-Real-IP，直连时退回 remote_addr。"""
    ip = (request.headers.get('X-Real-IP') or '').strip()
    if not ip:
        forwarded = (request.headers.get('X-Forwarded-For') or '').split(',')
        ip = forwarded[0].strip()
    return ip or (request.remote_addr or '')


def lookup_region(ip):
    """IP → (国家, 省, 市)。解析失败/内网地址返回 ('未知', '', '')。"""
    if not ip or not _load_xdb():
        return '未知', '', ''
    # 内网/回环/保留地址不在库里，直接标注，避免落成误导性的"未知"
    if (ip.startswith('127.') or ip.startswith('10.') or
            ip.startswith('192.168.') or ip.startswith('169.254.')):
        return '内网/本地', '', ''
    m = re.match(r'^172\.(1[6-9]|2\d|3[01])\.', ip)
    if m or ip.startswith('fc') or ip.startswith('fd') or ip.startswith('fe80'):
        return '内网/本地', '', ''
    try:
        s = xdb_searcher.new_with_buffer(xdb_util.IPv4, _xdb_buffer)
        # v4 库字段：国家|省份|城市|运营商|国家码，"0" 表示缺省
        parts = s.search(ip).split('|')
        country = parts[0] if parts and parts[0] != '0' else ''
        province = parts[1] if len(parts) > 1 and parts[1] != '0' else ''
        city = parts[2] if len(parts) > 2 and parts[2] != '0' else ''
        if province == 'Reserved':
            return '内网/本地', '', ''
        return country or '未知', province, city
    except Exception:
        return '未知', '', ''


def ensure_visitor_id(request):
    """取访客去重 ID：已有 cookie 直接用，没有则生成（由调用方种回响应）。"""
    return request.cookies.get(_visitor_cookie) or uuid.uuid4().hex


def visitor_cookie_name():
    return _visitor_cookie


def admin_cookie_name():
    return _admin_cookie


def get_admin_key():
    """管理页密钥：优先环境变量 ADMIN_STATS_KEY；否则首次访问自动生成并
    落盘 data/admin_key.txt。"""
    key = os.environ.get('ADMIN_STATS_KEY', '').strip()
    if key:
        return key
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if os.path.isfile(ADMIN_KEY_PATH):
            with open(ADMIN_KEY_PATH, encoding='utf-8') as f:
                key = f.read().strip()
            if key:
                return key
        key = uuid.uuid4().hex
        with open(ADMIN_KEY_PATH, 'w', encoding='utf-8') as f:
            f.write(key)
        return key
    except Exception:
        return ''


# --- SQLite ---

def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=10000')
    return conn


def _init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    with _connect() as conn:
        conn.executescript('''
            CREATE TABLE IF NOT EXISTS visits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                day TEXT NOT NULL,
                vid TEXT NOT NULL,
                ip TEXT DEFAULT '',
                country TEXT DEFAULT '',
                province TEXT DEFAULT '',
                city TEXT DEFAULT '',
                path TEXT DEFAULT '',
                domain TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_visits_day ON visits(day);

            -- 业务动作：kind = register / create_tree / import_members
            -- / add_member / add_relation / delete_member
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                day TEXT NOT NULL,
                vid TEXT NOT NULL,
                ip TEXT DEFAULT '',
                country TEXT DEFAULT '',
                province TEXT DEFAULT '',
                city TEXT DEFAULT '',
                kind TEXT NOT NULL,
                username TEXT DEFAULT '',
                tree_id INTEGER DEFAULT 0,
                tree_name TEXT DEFAULT '',
                detail TEXT DEFAULT '',
                amount INTEGER DEFAULT 0,
                domain TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_events_day ON events(day);
            CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind);
        ''')


def _migrate():
    """给早期建的库补新列（CREATE IF NOT EXISTS 不会改已有表结构）。"""
    with _connect() as conn:
        for table in ('visits', 'events'):
            cols = {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
            if 'domain' not in cols:
                conn.execute(
                    f'ALTER TABLE {table} ADD COLUMN domain TEXT DEFAULT ""')
            if 'country' not in cols:
                conn.execute(
                    f'ALTER TABLE {table} ADD COLUMN country TEXT DEFAULT ""')


_init_db()
_migrate()


def request_domain(request):
    """访客来自哪个域名：Nginx 已把 $host 写进 Host 头，去掉端口即可。"""
    return (request.host or '').split(':')[0].strip().lower()


def record_visit(vid, ip, path, domain=''):
    try:
        country, province, city = lookup_region(ip)
        now = time.time()
        with _connect() as conn:
            conn.execute(
                'INSERT INTO visits (ts, day, vid, ip, country, province, '
                'city, path, domain) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (int(now), time.strftime('%Y-%m-%d', time.localtime(now)),
                 vid, ip, country, province, city, path, domain or ''))
    except Exception:
        pass  # 统计是旁路功能，任何失败都不影响主流程


def record_event(vid, ip, kind, username='', tree_id=0, tree_name='',
                 detail='', amount=0, domain=''):
    """记录一次业务动作。kind 见 _init_db 注释；amount 是数量型指标。"""
    try:
        country, province, city = lookup_region(ip)
        now = time.time()
        with _connect() as conn:
            conn.execute(
                'INSERT INTO events (ts, day, vid, ip, country, province, '
                'city, kind, username, tree_id, tree_name, detail, amount, '
                'domain) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (int(now), time.strftime('%Y-%m-%d', time.localtime(now)),
                 vid, ip, country, province, city, kind, username or '',
                 int(tree_id or 0), tree_name or '', detail or '',
                 int(amount or 0), domain or ''))
    except Exception:
        pass


# --- 管理页查询 ---

def _q(sql, args=()):
    with _connect() as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def query_summary():
    """汇总卡片：今日/累计浏览量、访客、注册、建谱、导入成员总数。"""
    today = time.strftime('%Y-%m-%d')
    rows = _q('''
        SELECT
          (SELECT COUNT(*) FROM visits) AS pv_total,
          (SELECT COUNT(DISTINCT vid) FROM visits) AS uv_total,
          (SELECT COUNT(*) FROM visits WHERE day=?) AS pv_today,
          (SELECT COUNT(DISTINCT vid) FROM visits WHERE day=?) AS uv_today,
          (SELECT COUNT(*) FROM events WHERE kind='register') AS reg_total,
          (SELECT COUNT(*) FROM events WHERE kind='register' AND day=?)
              AS reg_today,
          (SELECT COUNT(*) FROM events WHERE kind='create_tree') AS tree_total,
          (SELECT COUNT(*) FROM events WHERE kind='create_tree' AND day=?)
              AS tree_today,
          (SELECT COALESCE(SUM(amount), 0) FROM events
             WHERE kind='import_members') AS imported_total,
          (SELECT COUNT(*) FROM events WHERE kind='import_members')
              AS import_times,
          (SELECT COUNT(DISTINCT username) FROM events
             WHERE kind IN ('create_tree','import_members','add_member')
               AND username IS NOT NULL) AS builders_total
    ''', (today, today, today, today))
    return rows[0] if rows else {}


def query_daily(days=30):
    """近 N 天逐日：浏览量 / 访客数 / 注册 / 建谱 / 导入成员数。"""
    return _q('''
        SELECT d.day,
               COALESCE(v.pv, 0) AS pv,
               COALESCE(v.uv, 0) AS uv,
               COALESCE(e.reg, 0) AS registers,
               COALESCE(e.trees, 0) AS trees,
               COALESCE(im.members, 0) AS imported
        FROM (SELECT day FROM visits
              UNION SELECT day FROM events) d
        LEFT JOIN (SELECT day, COUNT(*) pv, COUNT(DISTINCT vid) uv
                   FROM visits GROUP BY day) v ON v.day = d.day
        LEFT JOIN (SELECT day,
                     SUM(CASE WHEN kind='register' THEN 1 ELSE 0 END) reg,
                     SUM(CASE WHEN kind='create_tree' THEN 1 ELSE 0 END) trees
                   FROM events GROUP BY day) e ON e.day = d.day
        LEFT JOIN (SELECT day, SUM(amount) members FROM events
                   WHERE kind='import_members' GROUP BY day) im
          ON im.day = d.day
        ORDER BY d.day DESC LIMIT ?
    ''', (days,))


def query_regions(limit=50):
    """地域分布：国家 → 省 → 市，各自的访客数、浏览量、注册数。"""
    return _q('''
        SELECT v.country, v.province, v.city, v.uv, v.pv,
               COALESCE(r.reg, 0) AS registers
        FROM (SELECT country, province, city,
                     COUNT(DISTINCT vid) AS uv, COUNT(*) AS pv
              FROM visits WHERE province != '' OR country != ''
              GROUP BY country, province, city ORDER BY pv DESC LIMIT ?) v
        LEFT JOIN (SELECT country, province, city, COUNT(*) AS reg
                   FROM events WHERE kind='register'
                   GROUP BY country, province, city) r
          ON r.country = v.country AND r.province = v.province
         AND r.city = v.city
    ''', (limit,))


def query_domains(limit=10):
    """域名来源分布：各域名的访客数、浏览量、注册数。"""
    return _q('''
        SELECT v.domain, v.uv, v.pv, COALESCE(r.reg, 0) AS registers
        FROM (SELECT domain,
                     COUNT(DISTINCT vid) AS uv, COUNT(*) AS pv
              FROM visits GROUP BY domain ORDER BY pv DESC LIMIT ?) v
        LEFT JOIN (SELECT domain, COUNT(*) AS reg FROM events
                   WHERE kind='register' GROUP BY domain) r
          ON r.domain = v.domain
    ''', (limit,))


def _region_label(r):
    """国家 / 省 / 市拼接成展示串，缺省段跳过。"""
    return ' / '.join(x for x in (r['country'], r['province'], r['city'])
                      if x) or '—'


def query_recent_visits(limit=50):
    rows = _q('SELECT * FROM visits ORDER BY id DESC LIMIT ?', (limit,))
    for r in rows:
        r['time'] = time.strftime('%m-%d %H:%M:%S', time.localtime(r['ts']))
        r['region'] = _region_label(r)
    return rows


def query_recent_events(limit=50):
    rows = _q('SELECT * FROM events ORDER BY id DESC LIMIT ?', (limit,))
    for r in rows:
        r['time'] = time.strftime('%m-%d %H:%M:%S', time.localtime(r['ts']))
        r['region'] = _region_label(r)
    return rows


# --- 业务侧调用的便捷封装 ---

def track(request, kind, **kwargs):
    """在路由里调用：自动带出访客 ID / IP / 域名，调用方只管业务字段。"""
    try:
        vid = ensure_visitor_id(request)
        record_event(vid, client_ip(request), kind,
                     domain=request_domain(request), **kwargs)
    except Exception:
        pass
