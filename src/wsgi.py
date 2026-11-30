"""WSGI 入口：gunicorn 指向这个模块的 app 对象。

src/app.py 在导入时就会建库、导入公共族谱种子、加载 ip2region，
所以第一次启动会比之后慢一点（约 1~2 秒），属于正常现象。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_ROOT, 'src')
for _p in (_SRC, _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app import app  # noqa: E402,F401
