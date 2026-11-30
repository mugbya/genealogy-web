"""业务数据层 —— SQLite（WAL）+ 少量纯 SQL，无 ORM 依赖。

数据模型对齐桌面版（genealogy-tree 的 src-tauri/src/db/sqlite.rs），
保证同一个 CSV 在桌面版与网页版能互相导入：

    users              平台账号（网页版注册产生）
    trees              族谱；owner_user_id 为 NULL 表示公共只读谱
    members            家族成员；generation 由程序自动计算，用户不可改
    member_relations   关系；father/mother 方向为「子 → 父」，spouse 存一条
    relation_tags      自定义关系标签（配偶/父母子女/兄弟姐妹/特殊）

约定：所有对外函数在失败时抛异常，路由层负责转成 HTTP 响应；
统计等旁路功能才吞异常。
"""
import csv
import hashlib
import hmac
import io
import os
import re
import secrets
import sqlite3
import time

import config

# 关系类型：与桌面版 RELATION_TYPES 保持一致
RELATION_TYPES = {
    'father': '父亲',
    'mother': '母亲',
    'spouse': '配偶',
}

# 标签分类：与桌面版 RELATION_TAG_TYPES 保持一致
RELATION_TAG_TYPES = {
    'spouse': '配偶关系',
    'parent_child': '父母子女关系',
    'sibling': '兄弟姐妹关系',
    'special': '特殊标签',
}

# 首次创建族谱时写入的默认标签（覆盖桌面版文档里列举的常见用法）
DEFAULT_TAGS = [
    ('妻子', 'spouse', '#ef4444'),
    ('二夫人', 'spouse', '#f97316'),
    ('续弦', 'spouse', '#f59e0b'),
    ('再婚', 'spouse', '#84cc16'),
    ('离异', 'spouse', '#64748b'),
    ('妾女', 'spouse', '#a855f7'),
    ('招夫养子', 'spouse', '#14b8a6'),
    ('亲生', 'parent_child', '#22c55e'),
    ('收养', 'parent_child', '#06b6d4'),
    ('嫡出', 'parent_child', '#3b82f6'),
    ('庶出', 'parent_child', '#6366f1'),
    ('长子', 'sibling', '#0ea5e9'),
    ('次子', 'sibling', '#8b5cf6'),
    ('长女', 'sibling', '#ec4899'),
    ('次女', 'sibling', '#f43f5e'),
    ('幺女', 'sibling', '#d946ef'),
    ('烈士', 'special', '#dc2626'),
    ('革命烈士', 'special', '#b91c1c'),
    ('英雄烈士', 'special', '#991b1b'),
    ('抗日老兵', 'special', '#7c2d12'),
]

# 危险/保留用户名，避免与路由或未来功能冲突
_RESERVED_USERNAMES = {'admin', 'root', 'system', 'support', 'zupu', 'genealogy'}


# ---------------------------------------------------------------------------
# 连接与初始化
# ---------------------------------------------------------------------------

def connect():
    """打开业务库连接：行工厂返回 dict 风格的 Row，方便模板直接取字段。"""
    conn = sqlite3.connect(config.GENEALOGY_DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=10000')
    conn.execute('PRAGMA foreign_keys=ON')
    return conn


def _now():
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())


def init_db():
    os.makedirs(config.DATA_DIR, exist_ok=True)
    with connect() as conn:
        conn.executescript('''
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS trees (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_user_id INTEGER,
                name TEXT NOT NULL,
                surname TEXT,
                description TEXT,
                is_public INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (owner_user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_trees_owner ON trees(owner_user_id);

            CREATE TABLE IF NOT EXISTS members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tree_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                surname TEXT,
                gender TEXT NOT NULL DEFAULT 'male',
                generation INTEGER,
                generation_word TEXT,
                weight INTEGER NOT NULL DEFAULT 0,
                birth_date TEXT,
                death_date TEXT,
                is_deceased INTEGER NOT NULL DEFAULT 0,
                birth_place TEXT,
                occupation TEXT,
                photo_path TEXT,
                biography TEXT,
                remarkable_deeds TEXT,
                is_matrilocal INTEGER NOT NULL DEFAULT 0,
                is_adopted_son INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (tree_id) REFERENCES trees(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_members_tree ON members(tree_id);

            CREATE TABLE IF NOT EXISTS relation_tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tree_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                tag_type TEXT NOT NULL DEFAULT 'special',
                color TEXT NOT NULL DEFAULT '#64748b',
                created_at TEXT NOT NULL,
                FOREIGN KEY (tree_id) REFERENCES trees(id) ON DELETE CASCADE,
                UNIQUE (tree_id, name)
            );

            CREATE TABLE IF NOT EXISTS member_relations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tree_id INTEGER NOT NULL,
                from_member_id INTEGER NOT NULL,
                to_member_id INTEGER NOT NULL,
                relation_type TEXT NOT NULL,
                tag_id INTEGER,
                created_at TEXT NOT NULL,
                FOREIGN KEY (tree_id) REFERENCES trees(id) ON DELETE CASCADE,
                FOREIGN KEY (from_member_id) REFERENCES members(id) ON DELETE CASCADE,
                FOREIGN KEY (to_member_id) REFERENCES members(id) ON DELETE CASCADE,
                FOREIGN KEY (tag_id) REFERENCES relation_tags(id) ON DELETE SET NULL
            );
            CREATE INDEX IF NOT EXISTS idx_rel_from ON member_relations(from_member_id);
            CREATE INDEX IF NOT EXISTS idx_rel_to ON member_relations(to_member_id);
        ''')


# ---------------------------------------------------------------------------
# 用户
# ---------------------------------------------------------------------------

def hash_password(password):
    """PBKDF2-HMAC-SHA256，格式 salt$iterations$hash，不依赖第三方库。"""
    salt = secrets.token_hex(16)
    iterations = 200_000
    digest = hashlib.pbkdf2_hmac(
        'sha256', password.encode('utf-8'), salt.encode('utf-8'), iterations)
    return '{}${}${}'.format(salt, iterations, digest.hex())


def verify_password(password, stored):
    try:
        salt, iterations, expected = stored.split('$')
        digest = hashlib.pbkdf2_hmac(
            'sha256', password.encode('utf-8'), salt.encode('utf-8'),
            int(iterations))
        return hmac.compare_digest(digest.hex(), expected)
    except (ValueError, TypeError):
        return False


_USERNAME_RE = re.compile(r'^[A-Za-z0-9_\-.]{3,32}$')


def validate_username(username):
    username = (username or '').strip()
    if not _USERNAME_RE.match(username):
        return '用户名需为 3-32 位字母、数字、下划线、点或短横线'
    if username.lower() in _RESERVED_USERNAMES:
        return '该用户名已被保留，请换一个'
    return None


def validate_password(password):
    password = password or ''
    if len(password) < config.PASSWORD_MIN_LEN:
        return '密码至少 {} 位'.format(config.PASSWORD_MIN_LEN)
    if len(password) > 128:
        return '密码过长'
    return None


def create_user(username, password, role='user'):
    username = (username or '').strip()
    err = validate_username(username) or validate_password(password)
    if err:
        raise ValueError(err)
    now = _now()
    with connect() as conn:
        try:
            cur = conn.execute(
                'INSERT INTO users (username, password_hash, role, created_at, '
                'updated_at) VALUES (?, ?, ?, ?, ?)',
                (username, hash_password(password), role, now, now))
        except sqlite3.IntegrityError:
            raise ValueError('该用户名已被注册')
        return cur.lastrowid


def authenticate(username, password):
    """校验账号密码，成功返回用户 dict，失败返回 None。"""
    with connect() as conn:
        row = conn.execute(
            'SELECT * FROM users WHERE username = ?',
            ((username or '').strip(),)).fetchone()
    if not row or not verify_password(password or '', row['password_hash']):
        return None
    return dict(row)


def get_user(user_id):
    with connect() as conn:
        row = conn.execute('SELECT * FROM users WHERE id = ?',
                           (user_id,)).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# 族谱
# ---------------------------------------------------------------------------

def list_trees_for_user(user_id):
    """某用户自己的族谱（不含公共谱）。"""
    with connect() as conn:
        rows = conn.execute(
            'SELECT t.*, '
            '  (SELECT COUNT(*) FROM members m WHERE m.tree_id = t.id) '
            '  AS member_count '
            'FROM trees t WHERE t.owner_user_id = ? AND t.is_public = 0 '
            'ORDER BY t.updated_at DESC', (user_id,)).fetchall()
    return [dict(r) for r in rows]


def get_public_tree():
    with connect() as conn:
        row = conn.execute(
            'SELECT * FROM trees WHERE is_public = 1 ORDER BY id LIMIT 1'
        ).fetchone()
    return dict(row) if row else None


def get_tree(tree_id):
    with connect() as conn:
        row = conn.execute('SELECT * FROM trees WHERE id = ?',
                           (tree_id,)).fetchone()
    return dict(row) if row else None


def tree_member_count(tree_id):
    with connect() as conn:
        return conn.execute('SELECT COUNT(*) FROM members WHERE tree_id = ?',
                            (tree_id,)).fetchone()[0]


def create_tree(user_id, name, surname=None, description=None):
    name = (name or '').strip()
    if not name:
        raise ValueError('请填写族谱名称')
    if len(name) > 60:
        raise ValueError('族谱名称过长（最多 60 字）')
    owned = list_trees_for_user(user_id)
    if len(owned) >= config.MAX_TREES_PER_USER:
        raise ValueError('每个账号最多创建 {} 个族谱'.format(
            config.MAX_TREES_PER_USER))
    now = _now()
    with connect() as conn:
        cur = conn.execute(
            'INSERT INTO trees (owner_user_id, name, surname, description, '
            'is_public, created_at, updated_at) VALUES (?, ?, ?, ?, 0, ?, ?)',
            (user_id, name, (surname or '').strip() or None,
             (description or '').strip() or None, now, now))
        tree_id = cur.lastrowid
        for tag_name, tag_type, color in DEFAULT_TAGS:
            conn.execute(
                'INSERT OR IGNORE INTO relation_tags '
                '(tree_id, name, tag_type, color, created_at) '
                'VALUES (?, ?, ?, ?, ?)',
                (tree_id, tag_name, tag_type, color, now))
    return tree_id


def update_tree(tree_id, name=None, surname=None, description=None):
    fields, args = [], []
    if name is not None:
        name = name.strip()
        if not name:
            raise ValueError('族谱名称不能为空')
        fields.append('name = ?')
        args.append(name)
    if surname is not None:
        fields.append('surname = ?')
        args.append(surname.strip() or None)
    if description is not None:
        fields.append('description = ?')
        args.append(description.strip() or None)
    if not fields:
        return
    fields.append('updated_at = ?')
    args.extend([_now(), tree_id])
    with connect() as conn:
        conn.execute('UPDATE trees SET {} WHERE id = ?'.format(
            ', '.join(fields)), args)


def touch_tree(tree_id):
    with connect() as conn:
        conn.execute('UPDATE trees SET updated_at = ? WHERE id = ?',
                     (_now(), tree_id))


def delete_tree(tree_id):
    with connect() as conn:
        conn.execute('DELETE FROM trees WHERE id = ? AND is_public = 0',
                     (tree_id,))


def can_view(tree, user):
    if not tree:
        return False
    return bool(tree['is_public']) or (user and tree['owner_user_id'] == user['id'])


def can_edit(tree, user):
    if not tree or not user:
        return False
    return (not tree['is_public']) and tree['owner_user_id'] == user['id']


# ---------------------------------------------------------------------------
# 成员
# ---------------------------------------------------------------------------

_MEMBER_TEXT_FIELDS = (
    'surname', 'generation_word', 'birth_date', 'death_date', 'birth_place',
    'occupation', 'biography', 'remarkable_deeds', 'photo_path',
)
_MEMBER_FLAG_FIELDS = ('is_deceased', 'is_matrilocal', 'is_adopted_son')


def _clean_member_payload(data):
    payload = {}
    name = (data.get('name') or '').strip()
    if not name:
        raise ValueError('姓名必填')
    if len(name) > 40:
        raise ValueError('姓名过长')
    payload['name'] = name
    gender = (data.get('gender') or 'male').strip()
    payload['gender'] = 'female' if gender in ('female', '女') else 'male'
    for field in _MEMBER_TEXT_FIELDS:
        if field in data:
            value = data.get(field)
            payload[field] = (str(value).strip() or None) if value is not None else None
    for field in _MEMBER_FLAG_FIELDS:
        if field in data:
            payload[field] = 1 if data.get(field) in (True, 1, '1', 'on',
                                                      'true', 'yes') else 0
    if 'weight' in data:
        try:
            payload['weight'] = int(data.get('weight') or 0)
        except (TypeError, ValueError):
            payload['weight'] = 0
    return payload


def list_members(tree_id):
    with connect() as conn:
        rows = conn.execute(
            'SELECT * FROM members WHERE tree_id = ? '
            'ORDER BY COALESCE(generation, 999), weight, birth_date IS NULL, '
            'birth_date, id', (tree_id,)).fetchall()
    return [dict(r) for r in rows]


def get_member(tree_id, member_id):
    with connect() as conn:
        row = conn.execute(
            'SELECT * FROM members WHERE id = ? AND tree_id = ?',
            (member_id, tree_id)).fetchone()
    return dict(row) if row else None


def create_member(tree_id, data):
    payload = _clean_member_payload(data)
    if tree_member_count(tree_id) >= config.MAX_MEMBERS_PER_TREE:
        raise ValueError('单个族谱最多 {} 位成员'.format(
            config.MAX_MEMBERS_PER_TREE))
    now = _now()
    columns = ['tree_id'] + list(payload.keys()) + ['created_at', 'updated_at']
    values = [tree_id] + list(payload.values()) + [now, now]
    with connect() as conn:
        cur = conn.execute(
            'INSERT INTO members ({}) VALUES ({})'.format(
                ', '.join(columns), ', '.join('?' * len(columns))), values)
        member_id = cur.lastrowid
    recalc_generations(tree_id)
    touch_tree(tree_id)
    return member_id


def update_member(tree_id, member_id, data):
    payload = _clean_member_payload(data)
    payload['updated_at'] = _now()
    assignments = ', '.join('{} = ?'.format(k) for k in payload)
    values = list(payload.values()) + [member_id, tree_id]
    with connect() as conn:
        cur = conn.execute(
            'UPDATE members SET {} WHERE id = ? AND tree_id = ?'.format(
                assignments), values)
        if cur.rowcount == 0:
            raise ValueError('成员不存在')
    recalc_generations(tree_id)
    touch_tree(tree_id)


def delete_member(tree_id, member_id):
    with connect() as conn:
        conn.execute('DELETE FROM members WHERE id = ? AND tree_id = ?',
                     (member_id, tree_id))
    recalc_generations(tree_id)
    touch_tree(tree_id)


# ---------------------------------------------------------------------------
# 关系
# ---------------------------------------------------------------------------

def list_relations(tree_id):
    with connect() as conn:
        rows = conn.execute(
            'SELECT mr.*, t.name AS tag_name, t.color AS tag_color '
            'FROM member_relations mr '
            'LEFT JOIN relation_tags t ON t.id = mr.tag_id '
            'WHERE mr.tree_id = ? ORDER BY mr.id', (tree_id,)).fetchall()
    return [dict(r) for r in rows]


def add_relation(tree_id, from_id, to_id, relation_type, tag_id=None):
    if relation_type not in RELATION_TYPES:
        raise ValueError('不支持的关系类型')
    try:
        from_id, to_id = int(from_id), int(to_id)
    except (TypeError, ValueError):
        raise ValueError('关系成员参数无效')
    if from_id == to_id:
        raise ValueError('不能与自己建立关系')
    with connect() as conn:
        ids = {r[0] for r in conn.execute(
            'SELECT id FROM members WHERE tree_id = ? AND id IN (?, ?)',
            (tree_id, from_id, to_id))}
        if ids != {from_id, to_id}:
            raise ValueError('成员不存在')
        # 重复关系直接忽略，不报错（表单重复提交更友好）
        exists = conn.execute(
            'SELECT 1 FROM member_relations WHERE tree_id = ? AND '
            'from_member_id = ? AND to_member_id = ? AND relation_type = ?',
            (tree_id, from_id, to_id, relation_type)).fetchone()
        if exists:
            return None
        # 配偶关系存一条；若反向已存在则视为重复
        if relation_type == 'spouse':
            reverse = conn.execute(
                'SELECT 1 FROM member_relations WHERE tree_id = ? AND '
                'from_member_id = ? AND to_member_id = ? AND '
                "relation_type = 'spouse'",
                (tree_id, to_id, from_id)).fetchone()
            if reverse:
                return None
        if tag_id in ('', None):
            tag_id = None
        else:
            try:
                tag_id = int(tag_id)
            except (TypeError, ValueError):
                tag_id = None
        cur = conn.execute(
            'INSERT INTO member_relations (tree_id, from_member_id, '
            'to_member_id, relation_type, tag_id, created_at) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (tree_id, from_id, to_id, relation_type, tag_id, _now()))
        relation_id = cur.lastrowid
    if relation_type in ('father', 'mother'):
        recalc_generations(tree_id)
    touch_tree(tree_id)
    return relation_id


def delete_relation(tree_id, relation_id):
    with connect() as conn:
        row = conn.execute(
            'SELECT relation_type FROM member_relations '
            'WHERE id = ? AND tree_id = ?', (relation_id, tree_id)).fetchone()
        if not row:
            return
        conn.execute('DELETE FROM member_relations WHERE id = ?',
                     (relation_id,))
    if row['relation_type'] in ('father', 'mother'):
        recalc_generations(tree_id)
    touch_tree(tree_id)


# ---------------------------------------------------------------------------
# 关系标签
# ---------------------------------------------------------------------------

def list_tags(tree_id):
    with connect() as conn:
        rows = conn.execute(
            'SELECT * FROM relation_tags WHERE tree_id = ? '
            'ORDER BY tag_type, id', (tree_id,)).fetchall()
    return [dict(r) for r in rows]


def create_tag(tree_id, name, tag_type='special', color='#64748b'):
    name = (name or '').strip()
    if not name:
        raise ValueError('标签名称必填')
    if tag_type not in RELATION_TAG_TYPES:
        raise ValueError('标签分类无效')
    if not re.match(r'^#[0-9a-fA-F]{6}$', color or ''):
        color = '#64748b'
    with connect() as conn:
        try:
            cur = conn.execute(
                'INSERT INTO relation_tags (tree_id, name, tag_type, color, '
                'created_at) VALUES (?, ?, ?, ?, ?)',
                (tree_id, name, tag_type, color, _now()))
        except sqlite3.IntegrityError:
            raise ValueError('同名标签已存在')
        return cur.lastrowid


def delete_tag(tree_id, tag_id):
    with connect() as conn:
        conn.execute('DELETE FROM relation_tags WHERE id = ? AND tree_id = ?',
                     (tag_id, tree_id))


# ---------------------------------------------------------------------------
# 代数自动计算（对齐桌面版 recalculate_generations 的规则）
# ---------------------------------------------------------------------------

def recalc_generations(tree_id):
    """按父母关系重算代数：根成员=1，子女=父/母代数+1。

    入赘/招夫养子只从配偶继承代数（与桌面版一致）。迭代到稳定为止，
    有环的异常数据保持原值兜底，不抛异常。
    """
    with connect() as conn:
        members = [dict(r) for r in conn.execute(
            'SELECT id, generation, is_matrilocal, is_adopted_son '
            'FROM members WHERE tree_id = ?', (tree_id,))]
        if not members:
            return
        relations = [dict(r) for r in conn.execute(
            'SELECT from_member_id, to_member_id, relation_type '
            'FROM member_relations WHERE tree_id = ?', (tree_id,))]

        gen = {m['id']: None for m in members}
        flags = {m['id']: (bool(m['is_matrilocal']), bool(m['is_adopted_son']))
                 for m in members}

        father = {}
        mother = {}
        spouses = {m['id']: set() for m in members}
        for rel in relations:
            a, b, kind = rel['from_member_id'], rel['to_member_id'], \
                rel['relation_type']
            if kind == 'father':
                father[a] = b
            elif kind == 'mother':
                mother[a] = b
            elif kind == 'spouse':
                spouses[a].add(b)
                spouses[b].add(a)

        # 第一步：没有父母且非入赘/招夫养子 => 第 1 代
        for mid in gen:
            matrilocal, adopted = flags[mid]
            if matrilocal or adopted:
                continue
            if mid not in father and mid not in mother:
                gen[mid] = 1

        # 第二/三步：交替继承父母与配偶代数，直到不再变化。
        # 关键约束：只有「本身没有父母」的成员才从配偶继承代数（入嫁/入赘者），
        # 否则夫妻双方会互相抬高代数，整棵树每轮 +1 直到撞上轮次上限。
        changed = True
        rounds = 0
        while changed and rounds <= len(members) + 2:
            changed = False
            rounds += 1
            for mid in gen:
                matrilocal, adopted = flags[mid]
                has_parent = mid in father or mid in mother
                if matrilocal or adopted or not has_parent:
                    candidate = max(
                        (gen[s] for s in spouses[mid] if gen[s]), default=None)
                else:
                    parent_gen = max(
                        (gen[p] for p in (father.get(mid), mother.get(mid))
                         if p is not None and gen[p]), default=None)
                    parent_based = parent_gen + 1 if parent_gen else None
                    spouse_based = max(
                        (gen[s] for s in spouses[mid] if gen[s]), default=None)
                    candidate = max(
                        (g for g in (parent_based, spouse_based)
                         if g is not None), default=None)
                if candidate and gen[mid] != candidate:
                    gen[mid] = candidate
                    changed = True

        updates = [(gen[m['id']] or 1, m['id']) for m in members
                   if (gen[m['id']] or 1) != m['generation']]
        if updates:
            conn.executemany(
                'UPDATE members SET generation = ? WHERE id = ?', updates)


# ---------------------------------------------------------------------------
# 族谱树结构（供 SVG 渲染与接口使用）
# ---------------------------------------------------------------------------

def build_tree(tree_id):
    """把平铺的成员/关系组装成以「无父母的根成员」为根的森林。

    返回 (roots, orphan_count)：
      roots = [{member, spouses, children, tag, ...}]
    夫妻双方都作为节点相互引用，渲染层负责选择主家一方展开。
    """
    members = list_members(tree_id)
    relations = list_relations(tree_id)
    if not members:
        return [], 0

    by_id = {m['id']: m for m in members}
    father, mother = {}, {}
    spouses = {m['id']: [] for m in members}
    spouse_tag = {}
    for rel in relations:
        a, b, kind = rel['from_member_id'], rel['to_member_id'], \
            rel['relation_type']
        if kind == 'father':
            father[a] = b
        elif kind == 'mother':
            mother[a] = b
        elif kind == 'spouse':
            if b not in spouses[a]:
                spouses[a].append(b)
            if a not in spouses[b]:
                spouses[b].append(a)
            spouse_tag[(a, b)] = rel
            spouse_tag[(b, a)] = rel

    children_map = {m['id']: [] for m in members}
    for mid, pid in father.items():
        if pid in children_map and mid in by_id:
            children_map[pid].append(mid)
    for mid, pid in mother.items():
        if pid in children_map and mid in by_id and mid not in children_map[pid]:
            children_map[pid].append(mid)

    def sort_key(mid):
        m = by_id[mid]
        return (m['weight'] or 0, m['birth_date'] or '9999', mid)

    for pid in children_map:
        children_map[pid].sort(key=sort_key)

    visited = set()

    def make_node(mid):
        visited.add(mid)
        m = by_id[mid]
        spouse_ids = sorted(spouses.get(mid, []), key=sort_key)
        spouse_nodes = []
        for sid in spouse_ids:
            sm = by_id[sid]
            # 配偶作为附属节点展示，同时标记已访问，避免它再单独成为根
            visited.add(sid)
            rel = spouse_tag.get((mid, sid)) or {}
            spouse_nodes.append({
                'member': sm,
                'tag_name': rel.get('tag_name'),
                'tag_color': rel.get('tag_color'),
            })
        node_children = []
        # 子女取「本人 + 所有配偶」的并集：这样嫁入一方带来的子女、
        # 以及配偶与他人所生的子女都不会丢；同一孩子只挂一次。
        child_ids = []
        for pid in [mid] + spouse_ids:
            for cid in children_map.get(pid, []):
                if cid not in child_ids:
                    child_ids.append(cid)
        child_ids.sort(key=sort_key)
        for cid in child_ids:
            if cid in visited:
                continue
            node_children.append(make_node(cid))
        return {
            'member': m,
            'spouses': spouse_nodes,
            'children': node_children,
        }

    # 根节点选择：无父母的成员里，只把「本家」一方作为根展开。
    # 嫁入/入赘的一方（有配偶、但配偶自己有父母）只作为配偶节点出现；
    # 一对夫妻都无父母时，按「有子女 > 与族谱同姓 > id 小」选一个当主根。
    surname = None
    tree = get_tree(tree_id)
    if tree:
        surname = (tree['surname'] or '').strip() or None

    candidates = [m for m in members
                  if not father.get(m['id']) and not mother.get(m['id'])]
    candidate_ids = {m['id'] for m in candidates}

    # 并查集：把互为配偶且都无父母的成员归为同一簇
    parent_of = {mid: mid for mid in candidate_ids}

    def find(x):
        while parent_of[x] != x:
            parent_of[x] = parent_of[parent_of[x]]
            x = parent_of[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent_of[rb] = ra

    for mid in candidate_ids:
        for sid in spouses.get(mid, []):
            if sid in candidate_ids:
                union(mid, sid)

    def root_priority(mid):
        m = by_id[mid]
        has_children = 1 if children_map.get(mid) else 0
        same_surname = 1 if surname and (m['surname'] or m['name'][:1]) == surname else 0
        male = 1 if m['gender'] == 'male' else 0
        # 数值越小优先级越高
        return (-has_children, -same_surname, -male, mid)

    # 每簇选一个代表作为根；代表之外的簇成员若配偶有父母，则不作为根
    chosen = {}
    for mid in sorted(candidate_ids, key=root_priority):
        root = find(mid)
        if root not in chosen:
            chosen[root] = mid

    primary_roots = set(chosen.values())

    roots = []
    for mid in sorted(primary_roots, key=root_priority):
        if mid in visited:
            continue
        roots.append(make_node(mid))

    # 兜底：剩余未访问（数据成环）的成员单独作为根，避免整棵树消失
    orphan_count = 0
    for m in members:
        mid = m['id']
        if mid in visited:
            continue
        orphan_count += 1
        roots.append(make_node(mid))

    return roots, orphan_count


def tree_statistics(tree_id):
    """成员数/代数/男女比例，用于工作台头部摘要。"""
    members = list_members(tree_id)
    if not members:
        return {'total': 0, 'generations': 0, 'male': 0, 'female': 0,
                'living': 0, 'deceased': 0}
    gens = [m['generation'] for m in members if m['generation']]
    return {
        'total': len(members),
        'generations': max(gens) if gens else 0,
        'male': sum(1 for m in members if m['gender'] == 'male'),
        'female': sum(1 for m in members if m['gender'] == 'female'),
        'living': sum(1 for m in members if not m['is_deceased']),
        'deceased': sum(1 for m in members if m['is_deceased']),
    }


# ---------------------------------------------------------------------------
# 成册（打印 / 导出 PDF）用的分组
# ---------------------------------------------------------------------------

# 中文数字：页码、代数都用它，和桌面版一致
_CN_DIGITS = '零壹贰叁肆伍陆柒捌玖'


def to_chinese_num(num):
    """1 -> 壹，10 -> 拾，12 -> 拾贰，35 -> 叁拾伍；超出两位数原样返回。"""
    try:
        num = int(num)
    except (TypeError, ValueError):
        return str(num)
    if num < 0:
        return str(num)
    if num < 10:
        return _CN_DIGITS[num]
    if num < 100:
        tens, ones = divmod(num, 10)
        head = '' if tens == 1 else _CN_DIGITS[tens]
        return head + '拾' + (_CN_DIGITS[ones] if ones else '')
    return str(num)


def _index_relations(members, relations):
    """把扁平关系整理成按成员索引的父/母/配偶/子女。"""
    by_id = {m['id']: m for m in members}
    father, mother = {}, {}
    spouses = {m['id']: [] for m in members}
    children = {m['id']: [] for m in members}
    for rel in relations:
        a, b, kind = rel['from_member_id'], rel['to_member_id'], \
            rel['relation_type']
        if a not in by_id or b not in by_id:
            continue
        if kind == 'father':
            father[a] = b
            children[b].append(a)
        elif kind == 'mother':
            mother[a] = b
            children[b].append(a)
        elif kind == 'spouse':
            if b not in spouses[a]:
                spouses[a].append(b)
            if a not in spouses[b]:
                spouses[b].append(a)
    return by_id, father, mother, spouses, children


def book_family_units(tree_id, surname=None):
    """牒记式成册用：按「户」分组，每户 = 户主 + 配偶 + 子女。

    一户对应一对夫妻（或独身但有子女者），这样每个人既出现在父辈的
    「子」行里，自己也能成户记载本支，与传统牒记谱的写法一致。
    只把配偶关系并成一组——兄弟姐妹各自成户，否则整谱会被并成一两户。
    """
    members = list_members(tree_id)
    if not members:
        return []
    relations = list_relations(tree_id)
    by_id, father, mother, spouses, children = _index_relations(
        members, relations)

    def is_own(m):
        """本族成员：姓氏匹配（没填姓氏的视为本族，与桌面版一致）。"""
        if not surname:
            return True
        return not m['surname'] or m['surname'] == surname

    own_ids = {m['id'] for m in members if is_own(m)}

    # 夫妻并成一组；不并兄弟姐妹
    root_of = {m['id']: m['id'] for m in members}

    def find(x):
        while root_of[x] != x:
            root_of[x] = root_of[root_of[x]]
            x = root_of[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            root_of[rb] = ra

    for mid, spouse_ids in spouses.items():
        for sid in spouse_ids:
            union(mid, sid)

    def head_priority(mid):
        m = by_id[mid]
        return (
            0 if children.get(mid) else 1,      # 有子女优先当户主
            0 if mid in own_ids else 1,          # 本族姓氏优先
            0 if m['gender'] == 'male' else 1,   # 男性优先
            m['generation'] or 999,
            m['id'],
        )

    # 候选户主：有配偶或有子女的人才成户，未婚无子女者只作为父辈的「子」出现
    groups = {}
    for mid in by_id:
        if not spouses.get(mid) and not children.get(mid):
            continue
        groups.setdefault(find(mid), []).append(mid)

    heads = {root: sorted(ids, key=head_priority)[0]
             for root, ids in groups.items()}

    # 先确定所有户主，才知道谁是「别人家的配偶」，避免重复计入子女
    spouse_ids_of_heads = set()
    for hid in heads.values():
        spouse_ids_of_heads.update(spouses.get(hid, []))

    units = []
    for root in sorted(heads, key=lambda r: head_priority(heads[r])):
        head_id = heads[root]
        head = by_id[head_id]

        spouse_objs = []
        for sid in spouses.get(head_id, []):
            tag = None
            for rel in relations:
                if rel['relation_type'] == 'spouse' and \
                        {rel['from_member_id'], rel['to_member_id']} == \
                        {head_id, sid}:
                    tag = rel.get('tag_name')
                    break
            spouse_objs.append({'member': by_id[sid], 'tag': tag})

        # 子女取「本人 + 所有配偶」名下的并集，同一孩子只列一次
        child_ids = []
        for pid in [head_id] + spouses.get(head_id, []):
            for cid in children.get(pid, []):
                if cid not in child_ids:
                    child_ids.append(cid)
        kid_objs = [by_id[c] for c in child_ids]
        kid_objs.sort(key=lambda m: (-(m['weight'] or 0),
                                     m['birth_date'] or '9999', m['id']))

        units.append({
            'head': head,
            'generation': head['generation'] or 1,
            'spouses': spouse_objs,
            'children': kid_objs,
            'father': by_id.get(father.get(head_id)),
            'mother': by_id.get(mother.get(head_id)),
        })

    units.sort(key=lambda u: (u['generation'], u['head']['id']))
    return units


def book_generation_groups(tree_id):
    """现代族谱书用：按代数分组，用于目录与分册区间。"""
    members = list_members(tree_id)
    groups = {}
    for m in members:
        groups.setdefault(m['generation'] or 1, []).append(m)
    out = []
    for gen in sorted(groups):
        out.append({'generation': gen,
                    'members': sorted(groups[gen],
                                      key=lambda m: (m['weight'] or 0,
                                                     m['birth_date'] or '9999',
                                                     m['id']))})
    return out


def book_member_relations(tree_id):
    """每位成员的亲属，供现代族谱书的详情页使用。"""
    members = list_members(tree_id)
    relations = list_relations(tree_id)
    by_id, father, mother, spouses, children = _index_relations(
        members, relations)
    out = {}
    for mid in by_id:
        out[mid] = {
            'father': by_id.get(father.get(mid)),
            'mother': by_id.get(mother.get(mid)),
            'spouses': [by_id[s] for s in spouses.get(mid, [])],
            'children': [by_id[c] for c in children.get(mid, [])],
        }
    return out


def book_volumes(tree_id, size=6):
    """把牒记式的户按 size 户一册切分，返回 [{index, units, start_gen, end_gen}]。"""
    units = book_family_units(tree_id, _tree_surname(tree_id))
    if not units:
        return []
    volumes = []
    for i in range(0, len(units), size):
        chunk = units[i:i + size]
        gens = [u['generation'] for u in chunk]
        volumes.append({
            'index': len(volumes) + 1,
            'units': chunk,
            'start_gen': min(gens),
            'end_gen': max(gens),
        })
    return volumes


def _tree_surname(tree_id):
    with connect() as conn:
        row = conn.execute('SELECT surname FROM trees WHERE id = ?',
                           (tree_id,)).fetchone()
        return (row['surname'] if row else None) or None


# ---------------------------------------------------------------------------
# CSV 导入（兼容桌面版模板：姓名,姓氏,字辈,性别,排序,出生日期,逝世日期,
#          是否离世,籍贯,职业,父亲,母亲,配偶,是否入赘,是否招夫养子,
#          生平简介,突出事迹）
# ---------------------------------------------------------------------------

def _split_names(value):
    if not value:
        return []
    return [p.strip() for p in re.split(r'[,，、;；]', value) if p.strip()]


def _yes(value):
    return (value or '').strip() in ('是', '1', 'true', 'True', 'Y', 'y', 'yes')


def import_csv(tree_id, csv_text, replace=False):
    """从 CSV 文本导入成员与关系，返回导入条数。

    同名成员按「先到先得」建立关系引用；关系在全部成员建完后统一处理，
    这样父子顺序颠倒的表格也能正确导入。
    """
    if csv_text.startswith('\ufeff'):
        csv_text = csv_text.lstrip('\ufeff')
    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames:
        raise ValueError('CSV 缺少表头')
    rows = [r for r in reader if (r.get('姓名') or '').strip()]
    if not rows:
        raise ValueError('CSV 中没有可用数据（缺少「姓名」列或内容为空）')
    if len(rows) > config.MAX_MEMBERS_PER_TREE:
        raise ValueError('单次导入最多 {} 位成员'.format(
            config.MAX_MEMBERS_PER_TREE))

    with connect() as conn:
        if replace:
            conn.execute('DELETE FROM member_relations WHERE tree_id = ?',
                         (tree_id,))
            conn.execute('DELETE FROM members WHERE tree_id = ?', (tree_id,))
        existing = {r['name']: r['id'] for r in conn.execute(
            'SELECT id, name FROM members WHERE tree_id = ? ORDER BY id',
            (tree_id,))}
        name_to_id = dict(existing)
        now = _now()
        created_ids = []
        for row in rows:
            name = (row.get('姓名') or '').strip()
            if name in name_to_id:
                member_id = name_to_id[name]
            else:
                # 桌面版导出的是「男/女」，Web 端与英文模板可能给
                # male/female/M/F，两种都认；缺省按男性处理
                gender = 'female' if (row.get('性别') or '').strip().lower() in (
                    '女', 'female', 'f', '0') else 'male'
                try:
                    weight = int((row.get('排序') or '0').strip() or 0)
                except ValueError:
                    weight = 0
                cur = conn.execute(
                    'INSERT INTO members (tree_id, name, surname, gender, '
                    'generation_word, weight, birth_date, death_date, '
                    'is_deceased, birth_place, occupation, biography, '
                    'remarkable_deeds, is_matrilocal, is_adopted_son, '
                    'created_at, updated_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (tree_id, name,
                     (row.get('姓氏') or '').strip() or None,
                     gender,
                     (row.get('字辈') or '').strip() or None,
                     weight,
                     (row.get('出生日期') or '').strip() or None,
                     (row.get('逝世日期') or '').strip() or None,
                     1 if _yes(row.get('是否离世')) else 0,
                     (row.get('籍贯') or '').strip() or None,
                     (row.get('职业') or '').strip() or None,
                     (row.get('生平简介') or '').strip() or None,
                     (row.get('突出事迹') or '').strip() or None,
                     1 if _yes(row.get('是否入赘')) else 0,
                     1 if _yes(row.get('是否招夫养子')) else 0,
                     now, now))
                member_id = cur.lastrowid
                name_to_id[name] = member_id
                created_ids.append(member_id)

        def add_rel(a, b, kind):
            if not a or not b or a == b:
                return
            if kind == 'spouse':
                dup = conn.execute(
                    'SELECT 1 FROM member_relations WHERE tree_id = ? AND '
                    "relation_type = 'spouse' AND ((from_member_id = ? AND "
                    'to_member_id = ?) OR (from_member_id = ? AND '
                    'to_member_id = ?))',
                    (tree_id, a, b, b, a)).fetchone()
            else:
                dup = conn.execute(
                    'SELECT 1 FROM member_relations WHERE tree_id = ? AND '
                    'from_member_id = ? AND to_member_id = ? AND '
                    'relation_type = ?', (tree_id, a, b, kind)).fetchone()
            if dup:
                return
            conn.execute(
                'INSERT INTO member_relations (tree_id, from_member_id, '
                'to_member_id, relation_type, created_at) '
                'VALUES (?, ?, ?, ?, ?)', (tree_id, a, b, kind, now))

        for row in rows:
            child_id = name_to_id.get((row.get('姓名') or '').strip())
            if not child_id:
                continue
            for parent_name in _split_names(row.get('父亲')):
                add_rel(child_id, name_to_id.get(parent_name), 'father')
            for parent_name in _split_names(row.get('母亲')):
                add_rel(child_id, name_to_id.get(parent_name), 'mother')
            for spouse_name in _split_names(row.get('配偶')):
                add_rel(child_id, name_to_id.get(spouse_name), 'spouse')

    recalc_generations(tree_id)
    touch_tree(tree_id)
    return len(created_ids)


# ---------------------------------------------------------------------------
# 公共族谱初始化
# ---------------------------------------------------------------------------

def ensure_public_tree():
    """首次启动把种子 CSV 导入为公共只读谱；已存在则跳过。"""
    if get_public_tree():
        return
    if not os.path.isfile(config.SEED_PUBLIC_TREE_CSV):
        return
    now = _now()
    with connect() as conn:
        cur = conn.execute(
            'INSERT INTO trees (owner_user_id, name, surname, description, '
            'is_public, created_at, updated_at) VALUES (NULL, ?, ?, ?, 1, ?, ?)',
            (config.SEED_PUBLIC_TREE_NAME, config.SEED_PUBLIC_TREE_SURNAME,
             '公共示范族谱：只读浏览，用于体验族谱树的展示效果。', now, now))
        tree_id = cur.lastrowid
        for tag_name, tag_type, color in DEFAULT_TAGS:
            conn.execute(
                'INSERT OR IGNORE INTO relation_tags '
                '(tree_id, name, tag_type, color, created_at) '
                'VALUES (?, ?, ?, ?, ?)',
                (tree_id, tag_name, tag_type, color, now))
    with open(config.SEED_PUBLIC_TREE_CSV, encoding='utf-8-sig') as fp:
        import_csv(tree_id, fp.read())
