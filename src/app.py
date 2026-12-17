"""祖谱 Web —— Flask 应用入口。

职责划分：
- 认证：注册/登录/登出（cookie session，服务端只存 user_id）
- 公共族谱：只读浏览（所有人可看，包括未登录访客）
- 个人族谱：登录用户创建、编辑自己家族的族谱（核心版 CRUD）
- 下载页：本地目录 + 腾讯云 COS + GitHub Releases 三渠道
- 统计：旁路 PV/UV 与业务事件，/admin/stats 密钥鉴权
"""
import io
import json
import os
import re
import sys

_SRC_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SRC_DIR)
for _p in (_SRC_DIR, _ROOT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from flask import (Flask, abort, g, jsonify, make_response, redirect,
                   render_template, request, send_file, session, url_for)
from werkzeug.exceptions import HTTPException

import config
import db
import stats as stats_mod

# 下载页按扩展名判断平台（长扩展名在前）
_DOWNLOAD_PLATFORM_BY_EXT = (
    ('.tar.gz', 'linux'),
    ('.appimage', 'linux'),
    ('.dmg', 'macos'),
    ('.pkg', 'macos'),
    ('.msi', 'windows'),
    ('.exe', 'windows'),
    ('.deb', 'linux'),
    ('.rpm', 'linux'),
)
_DOWNLOAD_GROUP_ORDER = ('windows', 'macos', 'linux')
_DOWNLOAD_GROUP_META = {
    'windows': ('Windows', 'bi-windows'),
    'macos': ('macOS', 'bi-apple'),
    'linux': ('Linux', 'bi-ubuntu'),
}
_DOWNLOAD_EXCLUDE_EXTS = (
    '.json', '.txt', '.md', '.sig', '.sha256', '.blockmap',
    # Tauri 自动更新用的差量包/清单，不是给人装的安装包
    '.nsis.zip', '.msi.zip', '.app.tar.gz', '.appimage.tar.gz',
)
# 同一「平台+架构」下，不同安装方式要各自保留（AppImage 与 deb 不能互相顶掉，
# exe 与 msi 也各留一份——有人习惯双击 exe，有人只认 msi），
# 所以去重槽位是「平台+架构+安装方式」
_DOWNLOAD_FORMAT_FAMILY = {
    '.msi': 'msi',
    '.exe': 'exe',
    '.dmg': 'dmg',
    '.pkg': 'pkg',
    '.appimage': 'appimage',
    '.deb': 'deb',
    '.rpm': 'rpm',
    '.tar.gz': 'tarball',
}
# 安装包来自哪个渠道；同一槽位同版本时本地镜像优先（国内下载更快）
_DOWNLOAD_SOURCE_LABELS = {
    'local': '本地镜像',
    'cos': 'COS 镜像',
    'github': 'GitHub',
}
_DOWNLOAD_SOURCE_RANK = {'local': 2, 'cos': 1, 'github': 0}

_VERSION_RE = re.compile(r'(\d+(?:\.\d+){1,3})')


app = Flask(__name__,
            template_folder=os.path.join(config.BASE_DIR, 'web', 'templates'),
            static_folder=os.path.join(config.BASE_DIR, 'web', 'static'))
app.config['SECRET_KEY'] = config.SECRET_KEY
app.config['SESSION_COOKIE_NAME'] = config.SESSION_COOKIE_NAME
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['MAX_CONTENT_LENGTH'] = config.MAX_CONTENT_LENGTH
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 31536000
app.permanent_session_lifetime = config.SESSION_LIFETIME


# ---------------------------------------------------------------------------
# 首次启动初始化
# ---------------------------------------------------------------------------
db.init_db()
db.ensure_public_tree()
# 启动即生成统计管理页密钥文件，部署完不用先访问一次才拿得到密钥
stats_mod.get_admin_key()


# ---------------------------------------------------------------------------
# 静态资源版本号 & 页面缓存
# ---------------------------------------------------------------------------
@app.url_defaults
def _add_static_version(endpoint, values):
    if endpoint != 'static':
        return
    filename = values.get('filename')
    if not filename:
        return
    try:
        values['v'] = int(os.stat(
            os.path.join(app.static_folder, filename)).st_mtime)
    except OSError:
        pass


@app.after_request
def _no_cache_html(response):
    """HTML 不缓存；静态资源已带版本号，可长缓存。"""
    if response.content_type and response.content_type.startswith('text/html'):
        response.headers['Cache-Control'] = 'no-cache'
    return response


# ---------------------------------------------------------------------------
# 请求上下文：当前用户 + 访问统计
# ---------------------------------------------------------------------------
@app.before_request
def _load_current_user():
    g.user = None
    user_id = session.get('uid')
    if user_id:
        user = db.get_user(user_id)
        if user:
            g.user = user
        else:
            session.clear()
    g.public_tree = db.get_public_tree()


@app.before_request
def _track_visit():
    """页面访问统计：只统计 GET 的 HTML 页面，静态资源与接口不算。"""
    if request.method != 'GET':
        return
    if request.path.startswith('/static') or request.path.startswith('/api'):
        return
    if request.path.startswith('/admin/stats'):
        return
    try:
        vid = stats_mod.ensure_visitor_id(request)
        g.visitor_id = vid
        g.new_visitor = request.cookies.get(
            stats_mod.visitor_cookie_name()) != vid
        stats_mod.record_visit(vid, stats_mod.client_ip(request),
                               request.path,
                               stats_mod.request_domain(request))
    except Exception:
        g.visitor_id = None
        g.new_visitor = False


@app.after_request
def _set_visitor_cookie(response):
    try:
        if getattr(g, 'new_visitor', False) and getattr(g, 'visitor_id', None):
            response.set_cookie(stats_mod.visitor_cookie_name(), g.visitor_id,
                                max_age=365 * 86400, httponly=True,
                                samesite='Lax')
    except Exception:
        pass
    return response


@app.context_processor
def _inject_globals():
    return {
        'site_name': config.SITE_NAME,
        'site_title': config.SITE_TITLE,
        'site_subtitle': config.SITE_SUBTITLE,
        'current_user': g.get('user'),
        'public_tree': g.get('public_tree'),
        'relation_types': db.RELATION_TYPES,
        'tag_types': db.RELATION_TAG_TYPES,
        'max_trees': config.MAX_TREES_PER_USER,
    }


# ---------------------------------------------------------------------------
# 错误页
# ---------------------------------------------------------------------------
@app.errorhandler(HTTPException)
def _http_error(err):
    if request.path.startswith('/api/'):
        return jsonify({'ok': False, 'error': err.description}), err.code
    return render_template('error.html', code=err.code,
                           message=err.description), err.code


@app.errorhandler(Exception)
def _unhandled(err):
    app.logger.exception('unhandled error on %s', request.path)
    if request.path.startswith('/api/'):
        return jsonify({'ok': False, 'error': '服务器内部错误'}), 500
    return render_template('error.html', code=500,
                           message='服务器内部错误，请稍后重试'), 500


# ---------------------------------------------------------------------------
# 认证辅助
# ---------------------------------------------------------------------------
def login_user(user):
    session.permanent = True
    session['uid'] = user['id']


def require_login():
    """未登录跳登录页，并带上回跳地址。"""
    if not g.user:
        return redirect(url_for('login_page', next=request.full_path))
    return None


def _safe_next(target):
    """只允许站内相对地址，防开放重定向。"""
    if not target:
        return url_for('index')
    parsed = urllib.parse.urlparse(target)
    if parsed.scheme or parsed.netloc:
        return url_for('index')
    if not target.startswith('/'):
        return url_for('index')
    return target


def _tree_or_404(tree_id):
    tree = db.get_tree(tree_id)
    if not tree:
        abort(404)
    return tree


def _require_view(tree):
    if not db.can_view(tree, g.user):
        abort(404)


def _require_edit(tree):
    if not db.can_edit(tree, g.user):
        if tree['is_public']:
            abort(403, '公共族谱为只读，不能编辑')
        abort(403, '无权编辑该族谱')


# ---------------------------------------------------------------------------
# 落地页 / 认证
# ---------------------------------------------------------------------------
@app.route('/')
def index():
    my_trees = db.list_trees_for_user(g.user['id']) if g.user else []
    public_tree = g.public_tree
    public_stats = (db.tree_statistics(public_tree['id'])
                    if public_tree else None)
    featured_members = []
    generation_counts = []
    if public_tree:
        members = db.list_members(public_tree['id'])
        members_by_name = {m['name']: m for m in members}
        counts = {}
        for member in members:
            generation = member['generation'] or 0
            if generation:
                counts[generation] = counts.get(generation, 0) + 1
        max_count = max(counts.values(), default=1)
        generation_counts = [
            {'generation': generation, 'count': count,
             'percent': round(count * 100 / max_count)}
            for generation, count in sorted(counts.items())
        ]
        for name in ('贾宝玉', '林黛玉', '薛宝钗', '王熙凤', '贾探春'):
            member = members_by_name.get(name)
            if not member:
                continue
            featured_members.append({
                'name': member['name'],
                'generation': member['generation'],
                'occupation': member['occupation'],
                'biography': member['biography'] or member['remarkable_deeds'] or '',
            })
    return render_template('index.html', my_trees=my_trees,
                           public_stats=public_stats,
                           featured_members=featured_members,
                           generation_counts=generation_counts)


@app.route('/register', methods=['GET', 'POST'])
def register_page():
    if g.user:
        return redirect(url_for('index'))
    error = None
    form = {'username': '', 'next': request.args.get('next', '')}
    if request.method == 'POST':
        form['username'] = (request.form.get('username') or '').strip()
        form['next'] = request.form.get('next') or ''
        password = request.form.get('password') or ''
        confirm = request.form.get('password2') or ''
        if password != confirm:
            error = '两次输入的密码不一致'
        else:
            try:
                user_id = db.create_user(form['username'], password)
            except ValueError as exc:
                error = str(exc)
            else:
                login_user(db.get_user(user_id))
                stats_mod.track(request, 'register',
                                username=form['username'])
                return redirect(_safe_next(form['next']))
    return render_template('register.html', error=error, form=form)


@app.route('/login', methods=['GET', 'POST'])
def login_page():
    if g.user:
        return redirect(url_for('index'))
    error = None
    form = {'username': '', 'next': request.args.get('next', '')}
    if request.method == 'POST':
        form['username'] = (request.form.get('username') or '').strip()
        form['next'] = request.form.get('next') or ''
        user = db.authenticate(form['username'],
                               request.form.get('password') or '')
        if user:
            login_user(user)
            return redirect(_safe_next(form['next']))
        error = '用户名或密码错误'
    return render_template('login.html', error=error, form=form)


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('index'))


# ---------------------------------------------------------------------------
# 公共族谱（只读）
# ---------------------------------------------------------------------------
@app.route('/public')
def public_tree_page():
    tree = g.public_tree
    if not tree:
        abort(404, '公共族谱尚未初始化')
    return redirect(url_for('tree_view', tree_id=tree['id']))


@app.route('/tree/<int:tree_id>')
def tree_view(tree_id):
    """族谱浏览页：公共谱所有人可看；个人谱只有本人可看。"""
    tree = _tree_or_404(tree_id)
    _require_view(tree)
    editable = db.can_edit(tree, g.user)
    return render_template(
        'tree.html',
        tree=tree,
        editable=editable,
        stats=db.tree_statistics(tree_id),
        members=db.list_members(tree_id),
        relations=db.list_relations(tree_id),
        db_tags=db.list_tags(tree_id),
        tree_data=db.build_tree(tree_id)[0],
    )


@app.route('/api/tree/<int:tree_id>/data')
def api_tree_data(tree_id):
    tree = _tree_or_404(tree_id)
    _require_view(tree)
    roots, orphans = db.build_tree(tree_id)
    return jsonify({
        'ok': True,
        'tree': tree,
        'roots': roots,
        'orphans': orphans,
        'stats': db.tree_statistics(tree_id),
    })


# ---------------------------------------------------------------------------
# 个人族谱管理
# ---------------------------------------------------------------------------
@app.route('/trees')
def my_trees_page():
    resp = require_login()
    if resp:
        return resp
    return render_template('my_trees.html',
                           trees=db.list_trees_for_user(g.user['id']))


@app.route('/trees/new', methods=['POST'])
def create_tree_action():
    resp = require_login()
    if resp:
        return resp
    name = request.form.get('name') or ''
    surname = request.form.get('surname') or ''
    description = request.form.get('description') or ''
    try:
        tree_id = db.create_tree(g.user['id'], name, surname, description)
    except ValueError as exc:
        return redirect(url_for('my_trees_page', error=str(exc)))
    stats_mod.track(request, 'create_tree', username=g.user['username'],
                    tree_id=tree_id, tree_name=name.strip())
    return redirect(url_for('tree_view', tree_id=tree_id))


@app.route('/tree/<int:tree_id>/settings', methods=['POST'])
def tree_settings(tree_id):
    resp = require_login()
    if resp:
        return resp
    tree = _tree_or_404(tree_id)
    _require_edit(tree)
    try:
        db.update_tree(tree_id,
                       name=request.form.get('name'),
                       surname=request.form.get('surname'),
                       description=request.form.get('description'))
    except ValueError:
        pass
    return redirect(url_for('tree_view', tree_id=tree_id))


@app.route('/tree/<int:tree_id>/delete', methods=['POST'])
def tree_delete(tree_id):
    resp = require_login()
    if resp:
        return resp
    tree = _tree_or_404(tree_id)
    _require_edit(tree)
    db.delete_tree(tree_id)
    return redirect(url_for('my_trees_page'))


# ---------------------------------------------------------------------------
# 成员
# ---------------------------------------------------------------------------
@app.route('/api/tree/<int:tree_id>/members', methods=['POST'])
def api_create_member(tree_id):
    tree = _tree_or_404(tree_id)
    _require_edit(tree)
    data = request.get_json(silent=True) or request.form.to_dict()
    try:
        member_id = db.create_member(tree_id, data)
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400
    stats_mod.track(request, 'add_member', username=g.user['username'],
                    tree_id=tree_id, tree_name=tree['name'])
    return jsonify({'ok': True, 'id': member_id,
                    'tree': db.build_tree(tree_id)[0],
                    'stats': db.tree_statistics(tree_id)})


@app.route('/api/tree/<int:tree_id>/members/<int:member_id>',
           methods=['POST', 'PUT'])
def api_update_member(tree_id, member_id):
    tree = _tree_or_404(tree_id)
    _require_edit(tree)
    data = request.get_json(silent=True) or request.form.to_dict()
    try:
        db.update_member(tree_id, member_id, data)
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400
    return jsonify({'ok': True, 'tree': db.build_tree(tree_id)[0],
                    'stats': db.tree_statistics(tree_id)})


@app.route('/api/tree/<int:tree_id>/members/<int:member_id>/delete',
           methods=['POST', 'DELETE'])
def api_delete_member(tree_id, member_id):
    tree = _tree_or_404(tree_id)
    _require_edit(tree)
    db.delete_member(tree_id, member_id)
    stats_mod.track(request, 'delete_member', username=g.user['username'],
                    tree_id=tree_id, tree_name=tree['name'])
    return jsonify({'ok': True, 'tree': db.build_tree(tree_id)[0],
                    'stats': db.tree_statistics(tree_id)})


# ---------------------------------------------------------------------------
# 关系
# ---------------------------------------------------------------------------
@app.route('/api/tree/<int:tree_id>/relations', methods=['POST'])
def api_add_relation(tree_id):
    tree = _tree_or_404(tree_id)
    _require_edit(tree)
    data = request.get_json(silent=True) or request.form.to_dict()
    try:
        relation_id = db.add_relation(
            tree_id, data.get('from_member_id'), data.get('to_member_id'),
            data.get('relation_type'), data.get('tag_id'))
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400
    if relation_id:
        stats_mod.track(request, 'add_relation', username=g.user['username'],
                        tree_id=tree_id, tree_name=tree['name'])
    return jsonify({'ok': True, 'id': relation_id,
                    'tree': db.build_tree(tree_id)[0],
                    'stats': db.tree_statistics(tree_id)})


@app.route('/api/tree/<int:tree_id>/relations/<int:relation_id>/delete',
           methods=['POST', 'DELETE'])
def api_delete_relation(tree_id, relation_id):
    tree = _tree_or_404(tree_id)
    _require_edit(tree)
    db.delete_relation(tree_id, relation_id)
    return jsonify({'ok': True, 'tree': db.build_tree(tree_id)[0],
                    'stats': db.tree_statistics(tree_id)})


# ---------------------------------------------------------------------------
# 关系标签
# ---------------------------------------------------------------------------
@app.route('/api/tree/<int:tree_id>/tags', methods=['GET', 'POST'])
def api_tags(tree_id):
    tree = _tree_or_404(tree_id)
    if request.method == 'GET':
        _require_view(tree)
        return jsonify({'ok': True, 'tags': db.list_tags(tree_id)})
    _require_edit(tree)
    data = request.get_json(silent=True) or request.form.to_dict()
    try:
        tag_id = db.create_tag(tree_id, data.get('name'),
                               data.get('tag_type', 'special'),
                               data.get('color', '#64748b'))
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400
    return jsonify({'ok': True, 'id': tag_id, 'tags': db.list_tags(tree_id)})


@app.route('/api/tree/<int:tree_id>/tags/<int:tag_id>/delete',
           methods=['POST', 'DELETE'])
def api_delete_tag(tree_id, tag_id):
    tree = _tree_or_404(tree_id)
    _require_edit(tree)
    db.delete_tag(tree_id, tag_id)
    return jsonify({'ok': True, 'tags': db.list_tags(tree_id)})


# ---------------------------------------------------------------------------
# CSV 导入
# ---------------------------------------------------------------------------
@app.route('/api/tree/<int:tree_id>/import', methods=['POST'])
def api_import(tree_id):
    tree = _tree_or_404(tree_id)
    _require_edit(tree)
    uploaded = request.files.get('file')
    replace = request.form.get('replace') in ('1', 'on', 'true')
    if uploaded:
        raw = uploaded.read()
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = raw.decode('gb18030', errors='replace')
    else:
        text = request.form.get('csv') or ''
    if not text.strip():
        return jsonify({'ok': False, 'error': '没有可导入的内容'}), 400
    try:
        count = db.import_csv(tree_id, text, replace=replace)
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400
    stats_mod.track(request, 'import_members', username=g.user['username'],
                    tree_id=tree_id, tree_name=tree['name'],
                    amount=count)
    return jsonify({'ok': True, 'count': count,
                    'tree': db.build_tree(tree_id)[0],
                    'stats': db.tree_statistics(tree_id)})


@app.route('/tree/<int:tree_id>/export.csv')
def export_csv(tree_id):
    """导出与桌面版模板同格式的 CSV，方便在桌面版里继续编辑。"""
    tree = _tree_or_404(tree_id)
    _require_view(tree)
    members = db.list_members(tree_id)
    relations = db.list_relations(tree_id)
    by_id = {m['id']: m for m in members}
    father, mother, spouses = {}, {}, {}
    for rel in relations:
        a, b = rel['from_member_id'], rel['to_member_id']
        if rel['relation_type'] == 'father':
            father[a] = b
        elif rel['relation_type'] == 'mother':
            mother[a] = b
        elif rel['relation_type'] == 'spouse':
            spouses.setdefault(a, []).append(b)

    def name_of(mid):
        return by_id[mid]['name'] if mid in by_id else ''

    import csv
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(['姓名', '姓氏', '字辈', '性别', '排序', '出生日期',
                     '逝世日期', '是否离世', '籍贯', '职业', '父亲', '母亲',
                     '配偶', '是否入赘', '是否招夫养子', '生平简介', '突出事迹'])
    for m in members:
        writer.writerow([
            m['name'], m['surname'] or '', m['generation_word'] or '',
            '男' if m['gender'] == 'male' else '女',
            m['weight'] or '', m['birth_date'] or '', m['death_date'] or '',
            '是' if m['is_deceased'] else '否', m['birth_place'] or '',
            m['occupation'] or '', name_of(father.get(m['id'])),
            name_of(mother.get(m['id'])),
            ','.join(name_of(s) for s in spouses.get(m['id'], [])),
            '是' if m['is_matrilocal'] else '否',
            '是' if m['is_adopted_son'] else '否',
            m['biography'] or '', m['remarkable_deeds'] or '',
        ])
    data = buf.getvalue().encode('utf-8-sig')
    filename = '{}.csv'.format(tree['name'].replace('/', '_'))
    return send_file(io.BytesIO(data), mimetype='text/csv; charset=utf-8',
                     as_attachment=True,
                     download_name=urllib.parse.quote(filename))


@app.route('/tree/<int:tree_id>/export.json')
def export_json(tree_id):
    """导出 JSON（成员 + 关系 + 标签），便于备份或迁移。"""
    tree = _tree_or_404(tree_id)
    _require_view(tree)
    payload = {
        'format': 'zupu-tree-v1',
        'exported_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'tree': {k: tree[k] for k in
                 ('name', 'surname', 'description', 'is_public')},
        'members': db.list_members(tree_id),
        'relations': db.list_relations(tree_id),
        'tags': db.list_tags(tree_id),
    }
    data = json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8')
    filename = '{}.json'.format(tree['name'].replace('/', '_'))
    return send_file(io.BytesIO(data), mimetype='application/json',
                     as_attachment=True,
                     download_name=urllib.parse.quote(filename))


@app.route('/tree/<int:tree_id>/book')
def tree_book(tree_id):
    """成册预览：传统牒记式 / 现代族谱书，可直接打印成 PDF。"""
    tree = _tree_or_404(tree_id)
    _require_view(tree)
    style = request.args.get('style', 'modern')
    if style not in ('modern', 'traditional'):
        style = 'modern'

    volume_no = request.args.get('volume', type=int)
    ctx = _book_context(tree, style, volume_no)
    # 记录成册导出的样式与册号，便于看出大家爱用哪种版式
    # amount 记「本次实际排进册里的人」，分册时按该册内容算。
    # 牒记式里一个人可能既在某户的「子」行、又自己成户，所以要按 id 去重，
    # 否则统计人数会明显偏大。
    if style == 'traditional':
        people = set()
        for u in (ctx['volume_units'] or ctx['units']):
            people.add(u['head']['id'])
            people.update(s['member']['id'] for s in u['spouses'])
            people.update(c['id'] for c in u['children'])
        book_people = len(people)
    else:
        book_people = len(ctx['book_members'])
    stats_mod.track(request, 'export_book',
                    username=g.user['username'] if g.user else None,
                    tree_id=tree['id'], tree_name=tree['name'],
                    detail='{}{}'.format(
                        '传统牒记式' if style == 'traditional' else '现代版',
                        ' 第{}册'.format(volume_no) if volume_no else ''),
                    amount=book_people)
    return render_template('book.html', tree=tree, style=style,
                           volume_no=volume_no, **ctx)


@app.route('/tree/<int:tree_id>/book.html')
def tree_book_export(tree_id):
    """下载可独立打开的成册 HTML（CSS 内联），浏览器里 Ctrl+P 存 PDF。"""
    tree = _tree_or_404(tree_id)
    _require_view(tree)
    style = request.args.get('style', 'modern')
    if style not in ('modern', 'traditional'):
        style = 'modern'
    volume_no = request.args.get('volume', type=int)
    ctx = _book_context(tree, style, volume_no)

    body = render_template(
        'book_traditional.html' if style == 'traditional'
        else 'book_modern.html', tree=tree, **ctx)
    html = render_template('book_standalone.html', tree=tree,
                           sheet_html=body, style=style)
    data = html.encode('utf-8')
    suffix = '传统牒记式' if style == 'traditional' else '现代版'
    if volume_no:
        suffix += '第{}册'.format(volume_no)
    filename = '{}-{}.html'.format(
        tree['name'].replace('/', '_'), suffix)
    return send_file(io.BytesIO(data),
                     mimetype='text/html; charset=utf-8',
                     as_attachment=True,
                     download_name=urllib.parse.quote(filename))


def _book_context(tree, style, volume_no=None):
    """成册模板共用的上下文：分组、分册、页码与中文数字。"""
    tree_id = tree['id']
    stats = db.tree_statistics(tree_id)
    generations = db.book_generation_groups(tree_id)
    members = db.list_members(tree_id)
    motto = '传承家族文化  弘扬优良家风'

    if style == 'traditional':
        units = db.book_family_units(tree_id, tree['surname'])
        volumes = db.book_volumes(tree_id, 6)
        volume_units = None
        volume_range = None
        if volume_no and 1 <= volume_no <= len(volumes):
            volume_units = volumes[volume_no - 1]['units']
            volume_range = '{}~{}'.format(
                volumes[volume_no - 1]['start_gen'],
                volumes[volume_no - 1]['end_gen'])
        return {
            'units': units,
            'volumes': volumes,
            'volume_units': volume_units or [],
            'volume_range': volume_range,
            'generations': generations,
            'book_members': members,
            'relations_of': db.book_member_relations(tree_id),
            'stats': stats,
            'motto': motto,
            'today': time.strftime('%Y-%m-%d'),
            'to_cn': db.to_chinese_num,
        }

    # 现代版支持按代数分册
    book_members = members
    volumes = []
    for group in generations:
        volumes.append({
            'index': len(volumes) + 1,
            'start_gen': group['generation'],
            'end_gen': group['generation'],
            'units': group['members'],
        })
    volume_range = None
    if volume_no and 1 <= volume_no <= len(generations):
        group = generations[volume_no - 1]
        book_members = group['members']
        volume_range = str(group['generation'])
    return {
        'units': [],
        'volumes': volumes,
        'volume_units': [],
        'volume_range': volume_range,
        'generations': generations,
        'book_members': book_members,
        'relations_of': db.book_member_relations(tree_id),
        'stats': stats,
        'motto': motto,
        'today': time.strftime('%Y-%m-%d'),
        'to_cn': db.to_chinese_num,
    }


@app.route('/templates/member-import.csv')
def download_import_template():
    """下载与桌面版一致的导入模板。"""
    try:
        with open(config.SEED_PUBLIC_TREE_CSV, 'rb') as fp:
            data = fp.read()
    except OSError:
        abort(404)
    return send_file(io.BytesIO(data), mimetype='text/csv; charset=utf-8',
                     as_attachment=True,
                     download_name='族谱导入模板.csv')


# ---------------------------------------------------------------------------
# 下载页
# ---------------------------------------------------------------------------
def _human_size(n):
    size = float(n)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if size < 1024 or unit == 'TB':
            return ('{:.0f} {}' if unit in ('B', 'TB')
                    else '{:.1f} {}').format(size, unit)
        size /= 1024.0
    return '{} TB'.format(size)


def _platform_of(name):
    lower = name.lower()
    for ext, p in _DOWNLOAD_PLATFORM_BY_EXT:
        if lower.endswith(ext):
            return p
    return 'other'


def _is_downloadable(name):
    lower = name.lower()
    return (not name.startswith('.')
            and not lower.endswith(_DOWNLOAD_EXCLUDE_EXTS))


def _arch_of(name):
    lower = name.lower()
    if 'arm64' in lower or 'aarch64' in lower:
        return 'arm64'
    if ('x64' in lower or 'win64' in lower or 'x86_64' in lower
            or 'x86-64' in lower or 'amd64' in lower or 'intel' in lower
            or 'universal' in lower):
        return 'x64'
    return ''


def _format_family(name):
    """同一种安装方式归为一类（msi/exe 都算 installer），用于去重槽位。"""
    lower = name.lower()
    for ext, family in _DOWNLOAD_FORMAT_FAMILY.items():
        if lower.endswith(ext):
            return family
    return lower.rsplit('.', 1)[-1] if '.' in lower else 'other'


_ARCH_LABELS = {
    ('macos', 'arm64'): 'M 系列芯片（Apple Silicon）',
    ('macos', 'x64'): 'Intel / 通用二进制',
    ('windows', 'x64'): '64 位（Intel/AMD）',
    ('windows', 'arm64'): 'ARM 版',
    ('linux', 'x64'): '64 位（Intel/AMD）',
    ('linux', 'arm64'): 'ARM 版',
}


def _arch_label(platform, arch):
    return _ARCH_LABELS.get((platform, arch), '')


def _arch_short(platform, arch):
    """下载卡片上的短标签；同平台只有一种架构时留空，避免噪音。"""
    if arch == 'arm64':
        return 'Apple Silicon' if platform == 'macos' else 'ARM'
    if arch == 'x64':
        return 'Intel' if platform == 'macos' else '64 位'
    return ''


# 安装方式的人话描述：用户不该靠猜扩展名
_FORMAT_LABELS = {
    'exe': ('EXE 安装包', '双击安装'),
    'msi': ('MSI 安装包', '双击安装'),
    'dmg': ('磁盘映像', '拖进「应用程序」'),
    'pkg': ('pkg 安装包', '双击安装'),
    'appimage': ('免安装', 'chmod +x 后直接运行'),
    'deb': ('deb 包', 'dpkg -i 安装'),
    'rpm': ('rpm 包', 'rpm -i 安装'),
    'tarball': ('压缩包', '解压后运行'),
}


def _format_label(family):
    return _FORMAT_LABELS.get(family, ('安装包', ''))


def _version_of(name):
    """从文件名/标签里取版本号：genealogy_1.0.1_aarch64.dmg → (1, 0, 1)。"""
    match = _VERSION_RE.search(name or '')
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split('.'))


def _download_item(name, url, size, date, sort_ts, source):
    """把本地 / COS / GitHub 三种来源的安装包统一成模板能用的结构。"""
    platform = _platform_of(name)
    arch = _arch_of(name)
    family = _format_family(name)
    version = _version_of(name)
    return {
        'name': name,
        'platform': platform,
        'arch': arch,
        'family': family,
        'arch_label': _arch_label(platform, arch),
        'arch_short': _arch_short(platform, arch),
        'format_label': _format_label(family)[0],
        'format_hint': _format_label(family)[1],
        'size': size,
        'date': date,
        'sort_ts': sort_ts,
        'version': version,
        'version_label': '.'.join(str(part) for part in version),
        'source': source,
        'source_label': _DOWNLOAD_SOURCE_LABELS[source],
        'url': url,
    }


def _local_download_items():
    try:
        names = sorted(os.listdir(config.DOWNLOADS_DIR))
    except OSError:
        names = []
    items = []
    for name in names:
        path = os.path.join(config.DOWNLOADS_DIR, name)
        if not os.path.isfile(path) or not _is_downloadable(name):
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        items.append(_download_item(
            name,
            url_for('download_file', filename=name),
            _human_size(st.st_size),
            time.strftime('%Y-%m-%d', time.localtime(st.st_mtime)),
            st.st_mtime,
            'local'))
    return items


_cos_list_cache = {'ts': 0.0, 'good': []}


def _http_get(url, timeout=5, headers=None):
    merged = {'User-Agent': 'zupu-web'}
    if headers:
        merged.update(headers)
    req = urllib.request.Request(url, headers=merged)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _cos_download_items():
    """匿名列举 COS 桶，返回安装包条目；失败回退上次成功结果。"""
    base = (config.COS_DOWNLOAD_BASE or '').rstrip('/')
    if not base:
        return []
    now = time.time()
    if now - _cos_list_cache['ts'] < config.COS_LIST_CACHE_SECONDS:
        return _cos_list_cache['good']
    items = []
    try:
        root = ET.fromstring(_http_get(base + '/?max-keys=1000'))
        ns = ''
        if root.tag.startswith('{'):
            ns = root.tag[:root.tag.index('}') + 1]
        for content in root.iter(ns + 'Contents'):
            key = content.findtext(ns + 'Key') or ''
            base_name = key.rsplit('/', 1)[-1]
            if (not key or key.endswith('/')
                    or not _is_downloadable(base_name)):
                continue
            modified = content.findtext(ns + 'LastModified') or ''
            try:
                sort_ts = time.mktime(
                    time.strptime(modified[:19], '%Y-%m-%dT%H:%M:%S'))
            except ValueError:
                sort_ts = 0.0
            items.append(_download_item(
                base_name,
                base + '/' + urllib.parse.quote(key),
                _human_size(int(content.findtext(ns + 'Size') or 0)),
                modified[:10],
                sort_ts,
                'cos'))
    except Exception:
        return _cos_list_cache['good']
    _cos_list_cache['ts'] = now
    _cos_list_cache['good'] = items
    return items


_GITHUB_API = 'https://api.github.com/repos/{}/releases/latest'
# 上次成功拿到的 API 结果（重启后还能用，不必等第一次请求成功）
_GITHUB_CACHE_PATH = os.path.join(config.RUNTIME_DIR, 'github-release.json')
# 仓库内快照：由 .github/workflows/sync-releases.yml 定时生成并同步到服务器
_GITHUB_SNAPSHOT_PATH = os.path.join(config.BASE_DIR, 'web', 'static',
                                     'releases.json')
# 内存缓存：成功后缓存 10 分钟；失败后只在 retry 窗口内重试，
# 避免 GitHub 限流/网络故障时每个请求都干等超时。
_github_cache = {'slug': '', 'ts': 0.0, 'ttl': 0.0, 'release': None}


def _github_repo_slug():
    """配置里可以写仓库主页、.git 地址或 owner/name，统一成 owner/name。"""
    repo = (config.GITHUB_REPO_URL or '').strip().rstrip('/')
    if repo.endswith('.git'):
        repo = repo[:-len('.git')]
    if 'github.com/' in repo:
        repo = repo.split('github.com/', 1)[-1].strip('/')
    if not repo or '/' not in repo:
        return ''
    return repo


def _github_release_url(slug):
    return 'https://github.com/{}/releases'.format(slug)


def _parse_iso_ts(value):
    try:
        return time.mktime(time.strptime(value[:19], '%Y-%m-%dT%H:%M:%S'))
    except (TypeError, ValueError):
        return 0.0


def _github_release_from_api(slug):
    data = json.loads(_http_get(
        _GITHUB_API.format(slug), timeout=6,
        headers={'Accept': 'application/vnd.github+json'}))
    tag = data.get('tag_name') or data.get('name') or ''
    published_at = data.get('published_at') or ''
    items = []
    for asset in data.get('assets') or []:
        name = asset.get('name') or ''
        if not name or not _is_downloadable(name):
            continue
        updated = asset.get('updated_at') or published_at
        items.append(_download_item(
            name,
            asset.get('browser_download_url') or '',
            _human_size(int(asset.get('size') or 0)),
            updated[:10],
            _parse_iso_ts(updated),
            'github'))
    if not items:
        raise ValueError('最新 Release 里没有可下载的安装包')
    return {
        'slug': slug,
        'tag': tag,
        'url': _github_release_url(slug),
        'date': published_at[:10],
        'source': 'api',
        'items': items,
    }


def _normalize_release_items(release):
    """缓存文件是 JSON，版本元组会退化成列表；补齐派生字段。

    不补的话，旧版本写下的缓存里没有 version_label，页面会直接 500；
    列表和元组混在一起比较版本号也会 TypeError。
    """
    for item in release.get('items') or []:
        name = item.get('name') or ''
        version = item.get('version')
        if not isinstance(version, tuple):
            version = _version_of(name)
            item['version'] = version
        if not item.get('version_label'):
            item['version_label'] = '.'.join(str(part) for part in version)
    return release


def _load_github_cache(slug):
    """读上次成功写入的 API 结果；仓库换了或文件损坏都当作没有。"""
    try:
        with open(_GITHUB_CACHE_PATH, encoding='utf-8') as fp:
            cached = json.load(fp)
    except (OSError, ValueError):
        return None
    if cached.get('slug') != slug or not cached.get('items'):
        return None
    cached['source'] = 'cache'
    return _normalize_release_items(cached)


def _save_github_cache(release):
    try:
        os.makedirs(config.RUNTIME_DIR, exist_ok=True)
        with open(_GITHUB_CACHE_PATH, 'w', encoding='utf-8') as fp:
            json.dump(release, fp, ensure_ascii=False)
    except OSError:
        pass


def _load_release_snapshot(slug):
    """读仓库内快照 web/static/releases.json。

    服务器访问不了 api.github.com（限流、网络受限）时，至少还有这份
    同源清单可用；内容由 sync-releases 工作流每 10 分钟刷新。
    """
    try:
        with open(_GITHUB_SNAPSHOT_PATH, encoding='utf-8') as fp:
            data = json.load(fp)
    except (OSError, ValueError):
        return None
    if data.get('repo') and data['repo'] != slug:
        return None
    items = []
    for f in data.get('files') or []:
        name = f.get('name') or ''
        if not name or not _is_downloadable(name):
            continue
        items.append(_download_item(
            name,
            f.get('url') or '',
            _human_size(int(f.get('size') or 0)),
            f.get('date') or '',
            _parse_iso_ts((f.get('date') or '') + 'T00:00:00'),
            'github'))
    if not items:
        return None
    return {
        'slug': slug,
        'tag': data.get('tag') or '',
        'url': _github_release_url(slug),
        'date': data.get('releaseDate') or '',
        'source': 'snapshot',
        'items': items,
    }


def _github_fallback(slug):
    """API 不通时的兜底：磁盘缓存与仓库快照里挑版本更新的那份。"""
    cached = _load_github_cache(slug)
    snapshot = _load_release_snapshot(slug)
    if cached and snapshot:
        cached_key = (_version_of(cached.get('tag')), cached.get('date') or '')
        snapshot_key = (_version_of(snapshot.get('tag')),
                        snapshot.get('date') or '')
        return snapshot if snapshot_key > cached_key else cached
    return cached or snapshot


def _github_release():
    """GitHub 最新 Release 与安装包清单。

    取数顺序：内存缓存 → GitHub API → 上次成功的磁盘缓存 → 仓库内快照。
    整个页面都在服务端取数，浏览器不会直连 api.github.com，
    所以匿名限流（60 次/小时按 IP）只可能影响本机，不会影响访客。
    """
    slug = _github_repo_slug()
    if not slug:
        return None
    now = time.time()
    if (_github_cache['slug'] == slug and _github_cache['release']
            and now < _github_cache['ts'] + _github_cache['ttl']):
        return _github_cache['release']
    try:
        release = _github_release_from_api(slug)
        _save_github_cache(release)
        ttl = config.GITHUB_RELEASE_CACHE_SECONDS
    except Exception:
        release = _github_fallback(slug)
        ttl = config.GITHUB_RELEASE_RETRY_SECONDS
        if release is None:
            release = {'slug': slug, 'tag': '', 'date': '', 'source': 'none',
                       'url': _github_release_url(slug), 'items': []}
    _github_cache.update(slug=slug, ts=now, ttl=ttl, release=release)
    return release


def _item_rank(item):
    """同一槽位内的优劣：版本号 > 时间 > 本地源 > 文件名。"""
    return (item['version'], item['sort_ts'],
            _DOWNLOAD_SOURCE_RANK[item['source']], item['name'])


def _list_download_groups(github=None):
    """合并本地 / COS / GitHub 三个渠道，按平台分组。

    去重槽位是「平台+架构+安装方式」：同一个 .dmg 只留版本最高的一份，
    但 mac 的 dmg 与 pkg、linux 的 AppImage 与 deb 各自独立保留。
    同版本同时存在时本地镜像优先——国内下载比 GitHub 快。
    """
    if github is None:
        github = _github_release()
    sources = _local_download_items() + _cos_download_items()
    if github:
        sources += github['items']
    by_name = {}
    for it in sources:
        by_name.setdefault(it['name'], it)
    latest = {}
    for it in by_name.values():
        key = (it['platform'], it['arch'], it['family'])
        cur = latest.get(key)
        if cur is None or _item_rank(it) > _item_rank(cur):
            latest[key] = it
    items = sorted(latest.values(), key=lambda it: (-it['sort_ts'], it['name']))
    groups = []
    for key in _DOWNLOAD_GROUP_ORDER:
        files = [it for it in items if it['platform'] == key]
        if not files:
            continue
        name, icon = _DOWNLOAD_GROUP_META[key]
        primary = _primary_file(files)
        groups.append({
            'key': key,
            'name': name,
            'icon': icon,
            'files': files,
            'primary': primary,
            # 卡片上直接标出「这个系统下的是哪个版本」，不用用户自己猜
            'version_label': primary['version_label'],
            'arch_count': len({f['arch'] for f in files if f['arch']}),
            'latest': max((f['date'] for f in files), default=''),
        })
    others = [it for it in items if it['platform'] == 'other']
    if others:
        groups.append({
            'key': 'other',
            'name': '其他',
            'icon': 'bi-file-earmark-zip',
            'files': others,
            'primary': others[0],
            'version_label': others[0]['version_label'],
            'arch_count': 0,
            'latest': max((f['date'] for f in others), default=''),
        })
    return groups


def _primary_file(files):
    """平台内推荐哪个包：优先原生安装包，其次架构默认值。

    架构默认 x64：mac 的 x64 包在 Apple Silicon 上能靠 Rosetta 跑，
    而 arm64 包在 Intel Mac 上直接打不开；浏览器支持 UA-CH 时 JS 再把
    Apple Silicon 访客换成原生 arm64 包（Safari 没有 UA-CH，只能拿保守选项）。
    Windows 下 exe 排在 msi 前面：双击就能装，不用管 msiexec。
    """
    def score(f):
        family_rank = {'exe': 0, 'msi': 1, 'dmg': 2, 'pkg': 3, 'deb': 4,
                       'appimage': 5, 'rpm': 6, 'tarball': 7}
        arch_rank = {'x64': 0, 'arm64': 1}
        return (family_rank.get(f['family'], 9),
                arch_rank.get(f['arch'], 2),
                -f['sort_ts'])
    return sorted(files, key=score)[0]


@app.route('/download')
def download_page():
    github = _github_release()
    groups = _list_download_groups(github)
    return render_template('download.html',
                           groups=groups,
                           github=github,
                           version=_latest_version(groups, github),
                           mac_command=config.MAC_INSTALL_COMMAND,
                           has_mac=any(g['key'] == 'macos' for g in groups),
                           detected=_detect_platform(groups),
                           total_files=sum(len(g['files']) for g in groups))


_UA_PLATFORM_HINTS = (
    ('windows', ('windows',)),
    ('macos', ('macintosh', 'mac os x', 'macos')),
    ('linux', ('linux', 'x11')),
)
# iPad 的 UA 里带 "like Mac OS X"，必须先排掉，否则会推一个装不上的 dmg
_UA_MOBILE_HINTS = ('iphone', 'ipad', 'ipod', 'android', 'mobile')


def _detect_platform(groups):
    """按 UA 猜平台并给出首推包。

    只是首屏的默认值：JS 会用 navigator.userAgentData 再校正一次架构
    （UA 字符串里的架构在 Apple Silicon 上常常仍写 Intel）。
    手机/平板没有对应安装包，返回 mobile 分支，页面改推网页版。
    猜不出或该平台没有包时返回 None，页面就不强调主按钮。
    """
    ua = (request.user_agent.string or '').lower()
    if not ua:
        return None
    if any(n in ua for n in _UA_MOBILE_HINTS):
        return {'platform': 'mobile', 'name': '手机 / 平板', 'file': None,
                'icon': 'bi-phone', 'label': ''}
    guess = None
    for platform, needles in _UA_PLATFORM_HINTS:
        if any(n in ua for n in needles):
            guess = platform
            break
    if guess is None:
        return None
    for g in groups:
        if g['key'] == guess:
            f = g['primary']
            return {
                'platform': guess,
                'name': g['name'],
                'icon': g['icon'],
                'file': f,
                'label': ' / '.join(
                    x for x in (f['arch_short'], f['format_label']) if x),
            }
    return None


def _latest_version(groups, github=None):
    """页面标语用的版本号：GitHub Release 的 tag 优先，其次文件名里的版本。"""
    tag_version = _version_of((github or {}).get('tag'))
    if tag_version:
        return '.'.join(str(part) for part in tag_version)
    newest = ()
    for group in groups:
        for f in group['files']:
            newest = max(newest, f['version'])
    return '.'.join(str(part) for part in newest) if newest else None


@app.route('/download/<path:filename>')
def download_file(filename):
    """以附件形式下发安装包；拒绝路径分隔符与目录穿越。"""
    if (filename != os.path.basename(filename) or filename.startswith('.')
            or filename != filename.strip()):
        abort(404)
    root = os.path.realpath(config.DOWNLOADS_DIR)
    full = os.path.realpath(os.path.join(root, filename))
    if not full.startswith(root + os.sep):
        abort(403)
    if not os.path.isfile(full):
        abort(404)
    return send_file(full, as_attachment=True, download_name=filename)


# ---------------------------------------------------------------------------
# 使用统计（密钥鉴权，不暴露页面存在）
# ---------------------------------------------------------------------------
@app.route('/admin/stats')
def admin_stats():
    expected = stats_mod.get_admin_key()
    key = request.args.get('key') or request.cookies.get(
        stats_mod.admin_cookie_name())
    if not expected or not key or key != expected:
        abort(404)

    resp = make_response(render_template(
        'admin_stats.html',
        summary=stats_mod.query_summary(),
        daily=stats_mod.query_daily(),
        regions=stats_mod.query_regions(),
        domains=stats_mod.query_domains(),
        recent_visits=stats_mod.query_recent_visits(),
        recent_events=stats_mod.query_recent_events(),
        event_labels=EVENT_LABELS,
    ))
    if request.args.get('key') == expected:
        resp.set_cookie(stats_mod.admin_cookie_name(), expected,
                        max_age=365 * 86400, httponly=True, samesite='Lax')
    return resp


EVENT_LABELS = {
    'register': '注册账号',
    'create_tree': '创建族谱',
    'import_members': '导入成员',
    'add_member': '新增成员',
    'add_relation': '新增关系',
    'delete_member': '删除成员',
    'export_book': '成册导出',
}


if __name__ == '__main__':
    print('统计管理页密钥：', stats_mod.get_admin_key())
    app.run(host=config.HOST, port=config.PORT, debug=config.DEBUG)
