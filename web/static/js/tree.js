/* ============================================================
   祖谱 Web — 族谱树渲染与工作台交互

   布局：经典「自上而下」树。每个节点是一个成员卡，配偶卡横向排在
   主卡右侧并连虚线；子女从主卡底部中线引出。整棵森林横向排布，
   每棵树独立计算宽度，避免互相挤压。

   交互：滚轮缩放（以光标为锚点）、拖拽平移、点节点选中并弹出详情、
   工具栏可切换显示配偶/生卒、按支系聚焦、导出 PNG。
   ============================================================ */
(function () {
    'use strict';

    var TREE_ID = window.TREE_ID;
    var EDITABLE = window.TREE_EDITABLE;
    var DATA = window.TREE_DATA || [];
    var MEMBERS = window.TREE_MEMBERS || [];
    var RELATIONS = window.TREE_RELATIONS || [];
    var TAGS = window.TREE_TAGS || [];

    var NODE_W = 132;
    var NODE_H = 66;
    var SPOUSE_W = 108;
    var SPOUSE_H = 56;
    var SPOUSE_GAP = 12;
    var H_GAP = 26;
    var V_GAP = 78;
    var PADDING = 48;

    var svg = document.getElementById('treeSvg');
    var canvas = document.getElementById('treeCanvas');
    var viewport = null;       // <g> 承载缩放/平移
    var state = {
        scale: 1,
        tx: 0,
        ty: 0,
        showSpouse: true,
        showName: true,
        rootId: 'all',
        selectedId: null,
    };

    var memberById = {};
    MEMBERS.forEach(function (m) { memberById[m.id] = m; });

    // ------------------------------------------------------------------
    // 布局计算
    // ------------------------------------------------------------------
    function nodeWidth(node) {
        if (!state.showSpouse || !node.spouses || !node.spouses.length) {
            return NODE_W;
        }
        return NODE_W + node.spouses.length * (SPOUSE_W + SPOUSE_GAP);
    }

    // 递归计算每棵子树的宽度，并为节点分配相对坐标
    function measure(node) {
        var selfW = nodeWidth(node);
        var children = node.children || [];
        var childWidths = children.map(measure);
        var childrenW = childWidths.reduce(function (a, b) { return a + b; }, 0)
            + Math.max(0, children.length - 1) * H_GAP;
        node._selfW = selfW;
        node._childrenW = childrenW;
        node._width = Math.max(selfW, childrenW);
        return node._width;
    }

    // 分配坐标：parent 在子树宽度居中，子女整体在下方居中
    function place(node, x, y, depth) {
        node._x = x;
        node._y = y;
        node._depth = depth;
        node._cx = x + node._width / 2;
        var children = node.children || [];
        if (!children.length) { return; }
        var total = children.reduce(function (sum, c) { return sum + c._width; }, 0)
            + Math.max(0, children.length - 1) * H_GAP;
        var cursor = x + (node._width - total) / 2;
        children.forEach(function (c) {
            place(c, cursor, y + NODE_H + V_GAP, depth + 1);
            cursor += c._width + H_GAP;
        });
    }

    function layoutForest(roots) {
        var cursor = PADDING;
        var maxDepth = 0;
        roots.forEach(function (root) {
            measure(root);
            place(root, cursor, PADDING, 0);
            cursor += root._width + H_GAP * 3;
        });
        roots.forEach(function walk(n) {
            if (n._depth > maxDepth) { maxDepth = n._depth; }
            (n.children || []).forEach(walk);
        });
        return {
            width: Math.max(cursor + PADDING, 480),
            height: PADDING * 2 + (maxDepth + 1) * NODE_H + maxDepth * V_GAP,
        };
    }

    // ------------------------------------------------------------------
    // 绘制
    // ------------------------------------------------------------------
    var NS = 'http://www.w3.org/2000/svg';

    function el(tag, attrs, text) {
        var node = document.createElementNS(NS, tag);
        if (attrs) {
            Object.keys(attrs).forEach(function (k) {
                node.setAttribute(k, attrs[k]);
            });
        }
        if (text !== undefined && text !== null) {
            node.textContent = text;
        }
        return node;
    }

    function shortLife(m) {
        var birth = (m.birth_date || '').slice(0, 4);
        var death = (m.death_date || '').slice(0, 4);
        if (!birth && !death) {
            return m.is_deceased ? '已故' : '';
        }
        return (birth || '?') + '–' + (death || (m.is_deceased ? '' : ''));
    }

    function nodeSubtitle(m) {
        var parts = [];
        if (state.showName) {
            var life = shortLife(m);
            if (life) { parts.push(life); }
        }
        if (m.generation_word) { parts.push('字辈 ' + m.generation_word); }
        return parts.join(' · ');
    }

    function drawCard(group, node, opts) {
        var m = node.member || node;
        var isMain = !opts || opts.main !== false;
        var w = isMain ? NODE_W : SPOUSE_W;
        var h = isMain ? NODE_H : SPOUSE_H;
        var cls = 'node-box ' + (isMain ? 'node-main' : 'node-spouse');
        if (m.gender === 'female') { cls += ' node-female'; }
        if (m.is_deceased) { cls += ' node-deceased'; }
        if (state.selectedId === m.id) { cls += ' node-selected'; }

        var g = el('g', { 'class': cls, 'data-member-id': m.id });
        g.appendChild(el('rect', {
            x: 0, y: 0, width: w, height: h,
            'class': isMain ? 'node-rect' : 'node-spouse-rect',
        }));
        // 左侧性别色条
        g.appendChild(el('rect', {
            x: 0, y: 0, width: 4, height: h, rx: 2,
            fill: m.gender === 'female' ? '#db2777' : '#0d9488',
        }));
        var name = m.name.length > 8 ? m.name.slice(0, 8) + '…' : m.name;
        g.appendChild(el('text', {
            x: 14, y: isMain ? 27 : 23,
            'class': 'node-name',
        }, name));
        var sub = nodeSubtitle(m);
        if (sub) {
            g.appendChild(el('text', {
                x: 14, y: isMain ? 47 : 41, 'class': 'node-sub',
            }, sub));
        }
        if (m.occupation && isMain) {
            var occ = m.occupation.length > 10
                ? m.occupation.slice(0, 10) + '…' : m.occupation;
            g.appendChild(el('text', {
                x: w - 10, y: h - 10, 'class': 'node-sub',
                'text-anchor': 'end', opacity: '.85',
            }, occ));
        }
        g.addEventListener('click', function (ev) {
            ev.stopPropagation();
            selectMember(m.id, true);
        });
        return g;
    }

    function drawNode(group, node) {
        var m = node.member;
        var gNode = el('g', {
            transform: 'translate(' + node._x + ',' + node._y + ')',
        });

        // 配偶卡：主卡右侧依次排列
        if (state.showSpouse) {
            (node.spouses || []).forEach(function (sp, i) {
                var sg = el('g', {
                    transform: 'translate(' +
                        (NODE_W + SPOUSE_GAP + i * (SPOUSE_W + SPOUSE_GAP)) +
                        ',' + ((NODE_H - SPOUSE_H) / 2 + 4) + ')',
                });
                sg.appendChild(drawCard(null, sp, { main: false }));
                // 夫妻连线
                var line = el('line', {
                    x1: NODE_W, y1: NODE_H / 2 + 4,
                    x2: NODE_W + SPOUSE_GAP - 2, y2: NODE_H / 2 + 4,
                    'class': 'link-spouse',
                });
                gNode.appendChild(line);
                if (sp.tag_name) {
                    sg.appendChild(el('text', {
                        x: SPOUSE_W / 2, y: SPOUSE_H + 12,
                        'class': 'spouse-tag-text', 'text-anchor': 'middle',
                    }, sp.tag_name));
                }
                gNode.appendChild(sg);
            });
        }

        // 主卡
        gNode.appendChild(drawCard(null, node, { main: true }));
        group.appendChild(gNode);

        // 子女连线 + 递归
        var children = node.children || [];
        if (children.length) {
            var startX = node._x + NODE_W / 2;
            var startY = node._y + NODE_H;
            var midY = startY + V_GAP / 2;
            var childXs = children.map(function (c) { return c._cx; });
            var minX = Math.min.apply(null, childXs);
            var maxX = Math.max.apply(null, childXs);

            group.appendChild(el('path', {
                d: 'M' + startX + ',' + startY + ' V' + midY,
                'class': 'link',
            }));
            if (children.length > 1 || Math.abs(minX - maxX) > 1) {
                group.appendChild(el('path', {
                    d: 'M' + minX + ',' + midY + ' H' + maxX,
                    'class': 'link',
                }));
            }
            children.forEach(function (c) {
                group.appendChild(el('path', {
                    d: 'M' + c._cx + ',' + midY + ' V' + c._y,
                    'class': 'link',
                }));
            });
        }
        children.forEach(function (c) { drawNode(group, c); });
    }

    function render() {
        var roots = DATA;
        if (state.rootId !== 'all') {
            var target = null;
            DATA.forEach(function find(n) {
                if (n.member.id === Number(state.rootId)) { target = n; }
                (n.children || []).forEach(find);
            });
            roots = target ? [target] : DATA;
        }

        while (svg.firstChild) { svg.removeChild(svg.firstChild); }
        if (!roots.length) { return; }

        var size = layoutForest(roots);
        // 关键：不用 viewBox 缩放。把 svg 的像素尺寸设成内容尺寸，
        // 让内部坐标 1:1 对应像素；缩放/平移全部交给 viewport 的 transform，
        // 否则宽谱（如红楼梦 2538px）会被 viewBox 压到 0.4 倍，字小到看不见。
        svg.setAttribute('viewBox', '0 0 ' + size.width + ' ' + size.height);
        svg.setAttribute('width', size.width);
        svg.setAttribute('height', size.height);
        svg.setAttribute('preserveAspectRatio', 'xMinYMin meet');
        svg.style.width = size.width + 'px';
        svg.style.height = size.height + 'px';

        viewport = el('g', { 'class': 'viewport' });
        svg.appendChild(viewport);

        // 代数标签（左缘）
        var genMax = 0;
        roots.forEach(function walk(n) {
            if (n._depth > genMax) { genMax = n._depth; }
            (n.children || []).forEach(walk);
        });
        for (var d = 0; d <= genMax; d++) {
            viewport.appendChild(el('text', {
                x: 8, y: PADDING + d * (NODE_H + V_GAP) + NODE_H / 2 + 4,
                'class': 'gen-label',
            }, '第' + (d + 1) + '世'));
        }

        roots.forEach(function (root) { drawNode(viewport, root); });

        state.baseWidth = size.width;
        state.baseHeight = size.height;
        autoFit();
    }

    // 首次渲染自动缩放到适应画布宽度（不放大超过 1 倍）
    function autoFit() {
        var rect = canvas.getBoundingClientRect();
        if (!rect.width || !state.baseWidth) { return; }
        var fit = Math.min(1, (rect.width - 24) / state.baseWidth);
        state.scale = Math.max(0.3, fit);
        // 适应宽度后，内容顶到画布左上角
        state.tx = 0;
        state.ty = 0;
        applyTransform();
    }

    // ------------------------------------------------------------------
    // 缩放 / 平移
    // ------------------------------------------------------------------
    // 内容以 1:1 像素坐标绘制，缩放与平移完全由 viewport 的 transform 承担。

    function applyTransform() {
        if (!viewport) { return; }
        // 以内容左上角为原点：先平移再缩放，内容始终从画布左上角展开
        viewport.setAttribute('transform',
            'translate(' + state.tx + ',' + state.ty + ') ' +
            'scale(' + state.scale + ')');
        var label = document.getElementById('zoomLabel');
        if (label) { label.textContent = Math.round(state.scale * 100) + '%'; }
    }

    function zoomAt(factor, clientX, clientY) {
        var rect = svg.getBoundingClientRect();
        // 光标在「内容坐标系」中的位置（不受当前 scale/tx 影响）
        var px = (clientX - rect.left - state.tx) / state.scale;
        var py = (clientY - rect.top - state.ty) / state.scale;
        var next = Math.min(3, Math.max(0.2, state.scale * factor));
        if (next === state.scale) { return; }
        state.scale = next;
        // 让光标下的内容点保持不动
        state.tx = clientX - rect.left - px * state.scale;
        state.ty = clientY - rect.top - py * state.scale;
        applyTransform();
    }

    var dragState = null;
    canvas.addEventListener('wheel', function (ev) {
        ev.preventDefault();
        var factor = ev.deltaY < 0 ? 1.12 : 1 / 1.12;
        zoomAt(factor, ev.clientX, ev.clientY);
    }, { passive: false });

    canvas.addEventListener('pointerdown', function (ev) {
        if (ev.button !== 0) { return; }
        if (ev.target.closest('.node-box')) { return; }
        dragState = {
            startX: ev.clientX, startY: ev.clientY,
            tx: state.tx, ty: state.ty,
        };
        canvas.classList.add('dragging');
        canvas.setPointerCapture(ev.pointerId);
    });
    canvas.addEventListener('pointermove', function (ev) {
        if (!dragState) { return; }
        state.tx = dragState.tx + (ev.clientX - dragState.startX);
        state.ty = dragState.ty + (ev.clientY - dragState.startY);
        applyTransform();
    });
    ['pointerup', 'pointercancel'].forEach(function (name) {
        canvas.addEventListener(name, function () {
            dragState = null;
            canvas.classList.remove('dragging');
        });
    });

    document.getElementById('btnZoomIn').addEventListener('click', function () {
        var rect = canvas.getBoundingClientRect();
        zoomAt(1.2, rect.left + rect.width / 2, rect.top + rect.height / 2);
    });
    document.getElementById('btnZoomOut').addEventListener('click', function () {
        var rect = canvas.getBoundingClientRect();
        zoomAt(1 / 1.2, rect.left + rect.width / 2, rect.top + rect.height / 2);
    });
    document.getElementById('btnFit').addEventListener('click', function () {
        autoFit();
    });
    document.getElementById('toggleSpouse').addEventListener('change', function (e) {
        state.showSpouse = e.target.checked;
        render();
    });
    document.getElementById('toggleName').addEventListener('change', function (e) {
        state.showName = e.target.checked;
        render();
    });

    // 支系聚焦菜单
    var rootMenu = document.getElementById('rootMenu');
    if (rootMenu) {
        rootMenu.addEventListener('click', function (ev) {
            var btn = ev.target.closest('[data-root]');
            if (!btn) { return; }
            state.rootId = btn.getAttribute('data-root');
            Array.prototype.forEach.call(
                rootMenu.querySelectorAll('.dropdown-item'),
                function (b) { b.classList.toggle('active', b === btn); });
            var label = document.getElementById('rootLabel');
            if (label) {
                label.textContent = btn.textContent.trim()
                    .replace(/（.*?）/, '');
            }
            render();
        });
    }

    // ------------------------------------------------------------------
    // 成员列表 / 搜索 / 详情
    // ------------------------------------------------------------------
    var memberList = document.getElementById('memberList');
    var searchInput = document.getElementById('memberSearch');
    if (searchInput) {
        searchInput.addEventListener('input', function () {
            var q = this.value.trim().toLowerCase();
            Array.prototype.forEach.call(
                memberList.querySelectorAll('.member-item'),
                function (item) {
                    var text = item.getAttribute('data-search') || '';
                    item.style.display = !q || text.indexOf(q) >= 0 ? '' : 'none';
                });
        });
    }

    function relationsOf(memberId) {
        return RELATIONS.filter(function (r) {
            return r.from_member_id === memberId || r.to_member_id === memberId;
        });
    }

    function relationLabel(rel, meId) {
        if (rel.relation_type === 'spouse') {
            return '配偶';
        }
        // father/mother 的 from 是子女、to 是父/母
        if (rel.from_member_id === meId) {
            return rel.relation_type === 'father' ? '父亲' : '母亲';
        }
        return rel.relation_type === 'father' ? '子女' : '子女';
    }

    function counterpartId(rel, meId) {
        return rel.from_member_id === meId
            ? rel.to_member_id : rel.from_member_id;
    }

    function escapeHtml(s) {
        return String(s == null ? '' : s)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;')
            .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    }

    function showDetail(memberId) {
        var m = memberById[memberId];
        var panel = document.getElementById('detailPanel');
        var body = document.getElementById('detailBody');
        if (!m || !panel || !body) { return; }
        panel.hidden = false;

        var fields = [
            ['性别', m.gender === 'female' ? '女' : '男'],
            ['代数', (m.generation || '?') + ' 世'],
            ['字辈', m.generation_word],
            ['出生', m.birth_date],
            ['逝世', m.death_date],
            ['是否离世', m.is_deceased ? '是' : '否'],
            ['籍贯', m.birth_place],
            ['职业', m.occupation],
            ['入赘', m.is_matrilocal ? '是' : ''],
            ['招夫养子', m.is_adopted_son ? '是' : ''],
        ];
        var html = '<div class="detail-name">' + escapeHtml(m.name) + '</div>';
        if (m.surname) {
            html += '<div class="text-muted small mb-2">' + escapeHtml(m.surname) +
                '氏</div>';
        }
        fields.forEach(function (pair) {
            if (!pair[1]) { return; }
            html += '<div class="detail-field"><span class="k">' + pair[0] +
                '</span><span class="v">' + escapeHtml(pair[1]) + '</span></div>';
        });

        var rels = relationsOf(memberId);
        if (rels.length) {
            html += '<div class="mt-3 mb-1 fw-semibold small">' +
                '<i class="bi bi-diagram-2"></i> 关系</div>';
            rels.forEach(function (rel) {
                var other = memberById[counterpartId(rel, memberId)];
                if (!other) { return; }
                var tag = rel.tag_name
                    ? '<span class="tag-chip" style="background:' +
                      escapeHtml(rel.tag_color || '#78716c') + '">' +
                      escapeHtml(rel.tag_name) + '</span>' : '';
                html += '<div class="rel-row">' +
                    '<span class="rel-type">' + relationLabel(rel, memberId) +
                    '</span>' +
                    '<a href="#" data-jump="' + other.id + '">' +
                    escapeHtml(other.name) + '</a>' + tag + '</div>';
            });
        }
        if (m.biography) {
            html += '<div class="mt-3 mb-1 fw-semibold small">' +
                '<i class="bi bi-journal-text"></i> 生平简介</div>' +
                '<div class="detail-bio">' + escapeHtml(m.biography) + '</div>';
        }
        if (m.remarkable_deeds) {
            html += '<div class="mt-3 mb-1 fw-semibold small">' +
                '<i class="bi bi-award"></i> 突出事迹</div>' +
                '<div class="detail-bio">' + escapeHtml(m.remarkable_deeds) + '</div>';
        }
        body.innerHTML = html;

        body.querySelectorAll('[data-jump]').forEach(function (a) {
            a.addEventListener('click', function (ev) {
                ev.preventDefault();
                selectMember(Number(a.getAttribute('data-jump')), true);
            });
        });

        if (EDITABLE) {
            var btn = document.getElementById('btnEditMember');
            if (btn) { btn.hidden = false; }
        }
    }

    function selectMember(memberId, scrollTo) {
        state.selectedId = memberId;
        Array.prototype.forEach.call(
            memberList ? memberList.querySelectorAll('.member-item') : [],
            function (item) {
                var active = Number(item.getAttribute('data-member-id')) === memberId;
                item.classList.toggle('active', active);
                if (active && scrollTo && item.scrollIntoView) {
                    item.scrollIntoView({ block: 'nearest' });
                }
            });
        render();
        showDetail(memberId);
        if (EDITABLE) {
            var editBtn = document.getElementById('btnEditMember');
            if (editBtn) {
                editBtn.onclick = function () { openMemberModal(memberId); };
            }
        }
    }

    if (memberList) {
        memberList.addEventListener('click', function (ev) {
            var item = ev.target.closest('.member-item');
            if (!item) { return; }
            selectMember(Number(item.getAttribute('data-member-id')), false);
        });
    }
    var closeBtn = document.getElementById('btnCloseDetail');
    if (closeBtn) {
        closeBtn.addEventListener('click', function () {
            document.getElementById('detailPanel').hidden = true;
            state.selectedId = null;
            render();
        });
    }

    // ------------------------------------------------------------------
    // 编辑：新增 / 修改 / 删除
    // ------------------------------------------------------------------
    var memberModalEl = document.getElementById('memberModal');
    var memberModal = (memberModalEl && window.bootstrap)
        ? new bootstrap.Modal(memberModalEl) : null;
    var memberForm = document.getElementById('memberForm');
    var currentEditId = null;

    function fillTagSelect() {
        var sel = document.getElementById('relTag');
        if (!sel) { return; }
        sel.innerHTML = '<option value="">无标签</option>';
        TAGS.forEach(function (t) {
            var opt = document.createElement('option');
            opt.value = t.id;
            opt.textContent = t.name;
            sel.appendChild(opt);
        });
    }

    function fillTargetSelect(excludeId) {
        var sel = document.getElementById('relTarget');
        if (!sel) { return; }
        sel.innerHTML = '<option value="">选择成员…</option>';
        MEMBERS.forEach(function (m) {
            if (m.id === excludeId) { return; }
            var opt = document.createElement('option');
            opt.value = m.id;
            opt.textContent = m.name +
                (m.generation ? '（' + m.generation + '世）' : '');
            sel.appendChild(opt);
        });
    }

    function renderRelationEditor(memberId) {
        var box = document.getElementById('relationEditor');
        if (!box) { return; }
        if (!memberId) {
            box.innerHTML = '<div class="form-hint">保存成员后即可添加父母与配偶关系。</div>';
            return;
        }
        var rels = relationsOf(memberId);
        if (!rels.length) {
            box.innerHTML = '<div class="form-hint">暂无关系</div>';
            return;
        }
        box.innerHTML = '';
        rels.forEach(function (rel) {
            var other = memberById[counterpartId(rel, memberId)];
            if (!other) { return; }
            var row = document.createElement('div');
            row.className = 'rel-row';
            var tag = rel.tag_name
                ? '<span class="tag-chip" style="background:' +
                  escapeHtml(rel.tag_color || '#78716c') + '">' +
                  escapeHtml(rel.tag_name) + '</span>' : '';
            row.innerHTML = '<span class="rel-type">' +
                relationLabel(rel, memberId) + '</span>' +
                '<span>' + escapeHtml(other.name) + '</span>' + tag;
            var del = document.createElement('button');
            del.type = 'button';
            del.className = 'btn btn-sm btn-link text-danger ms-auto p-0';
            del.innerHTML = '<i class="bi bi-x-circle"></i> 移除';
            del.addEventListener('click', function () {
                fetch('/api/tree/' + TREE_ID + '/relations/' + rel.id +
                      '/delete', { method: 'POST' })
                    .then(handleJson)
                    .then(function () { location.reload(); })
                    .catch(showToastError);
            });
            row.appendChild(del);
            box.appendChild(row);
        });
    }

    function openMemberModal(memberId) {
        if (!memberForm || !memberModal) { return; }
        currentEditId = memberId || null;
        memberForm.reset();
        fillTagSelect();
        fillTargetSelect(currentEditId);
        var title = document.getElementById('memberModalTitle');
        var delBtn = document.getElementById('btnDeleteMember');
        var relSection = document.getElementById('relationSection');

        if (memberId) {
            var m = memberById[memberId];
            if (!m) { return; }
            title.textContent = '编辑成员 · ' + m.name;
            ['name', 'surname', 'gender', 'generation_word', 'birth_date',
             'death_date', 'birth_place', 'occupation', 'biography',
             'remarkable_deeds', 'weight'].forEach(function (key) {
                var input = memberForm.elements[key];
                if (input) { input.value = m[key] == null ? '' : m[key]; }
            });
            memberForm.elements['is_deceased'].checked = !!m.is_deceased;
            memberForm.elements['is_matrilocal'].checked = !!m.is_matrilocal;
            memberForm.elements['is_adopted_son'].checked = !!m.is_adopted_son;
            if (delBtn) { delBtn.hidden = false; }
            if (relSection) { relSection.hidden = false; }
            renderRelationEditor(memberId);
        } else {
            title.textContent = '添加成员';
            if (delBtn) { delBtn.hidden = true; }
            if (relSection) { relSection.hidden = true; }
        }
        memberModal.show();
    }

    var addBtn = document.getElementById('btnAddMember');
    if (addBtn) {
        addBtn.addEventListener('click', function () { openMemberModal(null); });
    }

    function formPayload() {
        var payload = {};
        Array.prototype.forEach.call(memberForm.elements, function (input) {
            if (!input.name) { return; }
            if (input.type === 'checkbox') {
                payload[input.name] = input.checked ? 1 : 0;
            } else {
                payload[input.name] = input.value;
            }
        });
        // 姓氏留空则自动取名字首字
        if (!payload.surname && payload.name) {
            payload.surname = payload.name.trim().slice(0, 1);
        }
        delete payload.id;
        return payload;
    }

    if (memberForm) {
        memberForm.addEventListener('submit', function (ev) {
            ev.preventDefault();
            var payload = formPayload();
            var url = '/api/tree/' + TREE_ID + '/members';
            var method = 'POST';
            if (currentEditId) {
                url += '/' + currentEditId;
                method = 'PUT';
            }
            fetch(url, {
                method: method,
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            }).then(handleJson).then(function (data) {
                if (memberModal) { memberModal.hide(); }
                applyServerTree(data, currentEditId ? '保存成功' : '已添加成员');
            }).catch(showToastError);
        });
    }

    var delMemberBtn = document.getElementById('btnDeleteMember');
    if (delMemberBtn) {
        delMemberBtn.addEventListener('click', function () {
            if (!currentEditId) { return; }
            if (!confirm('删除该成员？与它相关的关系也会一并删除。')) { return; }
            fetch('/api/tree/' + TREE_ID + '/members/' + currentEditId + '/delete',
                  { method: 'POST' })
                .then(handleJson)
                .then(function (data) {
                    if (memberModal) { memberModal.hide(); }
                    document.getElementById('detailPanel').hidden = true;
                    state.selectedId = null;
                    applyServerTree(data, '已删除成员');
                })
                .catch(showToastError);
        });
    }

    var addRelBtn = document.getElementById('btnAddRelation');
    if (addRelBtn) {
        addRelBtn.addEventListener('click', function () {
            if (!currentEditId) { return; }
            var target = document.getElementById('relTarget').value;
            var type = document.getElementById('relType').value;
            var tag = document.getElementById('relTag').value;
            if (!target) {
                showToast('请先选择要关联的成员', 'warning');
                return;
            }
            fetch('/api/tree/' + TREE_ID + '/relations', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    from_member_id: currentEditId,
                    to_member_id: Number(target),
                    relation_type: type,
                    tag_id: tag || null,
                }),
            }).then(handleJson).then(function () {
                location.reload();
            }).catch(showToastError);
        });
    }

    // 导入
    var importForm = document.getElementById('importForm');
    if (importForm) {
        importForm.addEventListener('submit', function (ev) {
            ev.preventDefault();
            var errBox = document.getElementById('importError');
            var okBox = document.getElementById('importOk');
            errBox.classList.add('d-none');
            okBox.classList.add('d-none');
            var fd = new FormData(importForm);
            fetch('/api/tree/' + TREE_ID + '/import', {
                method: 'POST',
                body: fd,
            }).then(handleJson).then(function (data) {
                okBox.textContent = '导入完成，新增 ' + data.count + ' 位成员';
                okBox.classList.remove('d-none');
                setTimeout(function () { location.reload(); }, 900);
            }).catch(function (msg) {
                errBox.textContent = msg;
                errBox.classList.remove('d-none');
            });
        });
    }

    // ------------------------------------------------------------------
    // 服务端返回新树后整体刷新
    // ------------------------------------------------------------------
    function applyServerTree(data, message) {
        if (!data) { return; }
        if (data.tree) {
            DATA = data.tree;
            window.TREE_DATA = data.tree;
        }
        if (data.stats) {
            Object.keys(data.stats).forEach(function (key) {
                var node = document.querySelector('[data-stat="' + key + '"]');
                if (node) { node.textContent = data.stats[key]; }
            });
        }
        if (message) { showToast(message, 'success'); }
        // 成员与关系随树变化，重新拉一次接口保证列表/详情同步
        fetch('/api/tree/' + TREE_ID + '/data')
            .then(function (resp) { return resp.json(); })
            .then(function (payload) {
                if (!payload.ok) { return; }
                MEMBERS = [];
                (function walk(nodes) {
                    (nodes || []).forEach(function (n) {
                        MEMBERS.push(n.member);
                        (n.spouses || []).forEach(function (sp) {
                            MEMBERS.push(sp.member);
                        });
                        walk(n.children);
                    });
                })(payload.roots);
                memberById = {};
                MEMBERS.forEach(function (m) { memberById[m.id] = m; });
                DATA = payload.roots;
                render();
                if (state.selectedId && memberById[state.selectedId]) {
                    showDetail(state.selectedId);
                }
            });
    }

    // ------------------------------------------------------------------
    // 导出 PNG
    // ------------------------------------------------------------------
    document.getElementById('btnExportPng').addEventListener('click', function () {
        var width = Math.ceil(state.baseWidth) || 1200;
        var height = Math.ceil(state.baseHeight) || 800;
        var clone = svg.cloneNode(true);
        clone.setAttribute('width', width);
        clone.setAttribute('height', height);
        clone.style.width = width + 'px';
        clone.style.height = height + 'px';
        // 导出时恢复原始视图（不受当前缩放/平移影响）
        var vp = clone.querySelector('.viewport');
        if (vp) { vp.removeAttribute('transform'); }

        var style = document.createElementNS(NS, 'style');
        style.textContent = [
            '.node-rect{fill:#fff;stroke:#d6d3d1;stroke-width:1.2}',
            '.node-spouse-rect{fill:#fff;stroke:#fbcfe8;stroke-width:1.1}',
            '.node-selected .node-rect{stroke:#b91c1c;stroke-width:2.4;fill:#fff7f7}',
            '.node-deceased .node-rect{fill:#fafaf9}',
            '.node-name{font-size:15px;font-weight:700;fill:#1c1917;' +
                'font-family:"Songti SC",STSong,SimSun,serif}',
            '.node-sub{font-size:11px;fill:#a8a29e}',
            '.node-spouse .node-name{font-size:13.5px}',
            '.spouse-tag-text{font-size:10px;fill:#be185d}',
            '.link{fill:none;stroke:#c7c1b8;stroke-width:1.4}',
            '.link-spouse{fill:none;stroke:#f9a8d4;stroke-width:1.8;' +
                'stroke-dasharray:5 4}',
            '.gen-label{font-size:13px;fill:#a8a29e;letter-spacing:.1em}',
        ].join('\n');
        clone.insertBefore(style, clone.firstChild);

        // 背景
        var rect = document.createElementNS(NS, 'rect');
        rect.setAttribute('x', 0);
        rect.setAttribute('y', 0);
        rect.setAttribute('width', width);
        rect.setAttribute('height', height);
        rect.setAttribute('fill', '#fbf7f0');
        clone.insertBefore(rect, clone.firstChild);

        var source = new XMLSerializer().serializeToString(clone);
        var blob = new Blob([source], { type: 'image/svg+xml;charset=utf-8' });
        var url = URL.createObjectURL(blob);
        var img = new Image();
        var ratio = 2;
        img.onload = function () {
            var out = document.createElement('canvas');
            out.width = width * ratio;
            out.height = height * ratio;
            var ctx = out.getContext('2d');
            ctx.scale(ratio, ratio);
            ctx.fillStyle = '#fbf7f0';
            ctx.fillRect(0, 0, width, height);
            ctx.drawImage(img, 0, 0);
            URL.revokeObjectURL(url);
            out.toBlob(function (pngBlob) {
                var a = document.createElement('a');
                a.href = URL.createObjectURL(pngBlob);
                a.download = '族谱-' + new Date().toISOString().slice(0, 10) + '.png';
                document.body.appendChild(a);
                a.click();
                document.body.removeChild(a);
                setTimeout(function () { URL.revokeObjectURL(a.href); }, 4000);
            }, 'image/png');
        };
        img.onerror = function () {
            URL.revokeObjectURL(url);
            showToast('导出图片失败，请重试', 'danger');
        };
        img.src = url;
    });

    // ------------------------------------------------------------------
    // 工具
    // ------------------------------------------------------------------
    function handleJson(resp) {
        return resp.json().then(function (data) {
            if (!resp.ok || data.ok === false) {
                throw (data.error || ('请求失败（HTTP ' + resp.status + '）'));
            }
            return data;
        });
    }

    function showToastError(msg) { showToast(msg, 'danger'); }

    function showToast(message, kind) {
        var box = document.getElementById('toastBox');
        if (!box) {
            box = document.createElement('div');
            box.id = 'toastBox';
            box.style.cssText = 'position:fixed;left:50%;bottom:2rem;' +
                'transform:translateX(-50%);z-index:1090;display:flex;' +
                'flex-direction:column;gap:.5rem;align-items:center;';
            document.body.appendChild(box);
        }
        var item = document.createElement('div');
        item.className = 'alert alert-' + (kind || 'info') +
            ' shadow-sm mb-0 py-2 px-3 small';
        item.textContent = message;
        box.appendChild(item);
        setTimeout(function () {
            item.style.transition = 'opacity .3s';
            item.style.opacity = '0';
            setTimeout(function () { item.remove(); }, 320);
        }, 2600);
    }

    // ------------------------------------------------------------------
    // 启动
    // ------------------------------------------------------------------
    render();
    if (MEMBERS.length) {
        // 默认选中第一位根成员，右侧详情不留空
        var firstRoot = DATA.length ? DATA[0].member.id : null;
        if (firstRoot) { selectMember(firstRoot, false); }
    }
})();
