"""Gunicorn 生产入口：gunicorn -c deploy/gunicorn.conf.py src.wsgi:app

为什么用 2 个 worker 而不是更多：
- 每个 worker 都会把 11MB 的 ip2region.xdb 读进内存做地域解析，
  worker 越多内存占用越大；小站 2 个足够扛住日常流量。
- SQLite 用 WAL 模式，多 worker 并发读没问题，写入由 SQLite 自身串行化。
"""
import multiprocessing
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 注意：这里的变量名不能叫 config —— gunicorn 自己有个 config 设置项，
# 同名会被当成 gunicorn 配置覆盖掉，启动时报 "Not a string"。
import config as app_config  # noqa: E402

bind = '{}:{}'.format(app_config.HOST, app_config.PORT)
workers = int(os.environ.get('GUNICORN_WORKERS', '2'))
threads = int(os.environ.get('GUNICORN_THREADS', '4'))
worker_class = 'gthread'
timeout = 60
graceful_timeout = 30
keepalive = 5

# 反向代理后取真实 IP（统计模块按 X-Real-IP / X-Forwarded-For 解析，
# 必须信任一层的代理头，否则所有访客都会显示成 127.0.0.1）
forwarded_allow_ips = os.environ.get('FORWARDED_ALLOW_IPS', '127.0.0.1')

accesslog = os.path.join(ROOT, 'var', 'access.log')
errorlog = os.path.join(ROOT, 'var', 'error.log')
loglevel = os.environ.get('GUNICORN_LOG_LEVEL', 'info')
access_log_format = '%(h)s %(t)s "%(r)s" %(s)s %(b)s %(L)ss "%(a)s"'

# 前台运行（交给 systemd 托管），不要 daemonize
daemon = False
