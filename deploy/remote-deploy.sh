#!/usr/bin/env bash
# 服务器端部署脚本 —— 由 GitHub Actions 通过 ssh 执行，一般不手动运行：
#   ssh host "bash -s /tmp/xxx.env /opt/genealogy-web" < deploy/remote-deploy.sh
#
# 第 1 个参数是参数清单文件（KEY=VALUE，含敏感信息，脚本退出时删除），
# 第 2 个参数是部署目录。执行者要求是 root，或有免密 sudo。
#
# 代码已由 rsync 同步到部署目录（data/、var/、.env 不参与同步，
# 服务器上已有的数据库与运行数据不会被动）。
set -euo pipefail

ENV_FILE="${1:?缺少参数清单文件路径}"
DEPLOY_PATH="${2:-/opt/genealogy-web}"

# shellcheck source=/dev/null
source "$ENV_FILE"
trap 'rm -f "$ENV_FILE"' EXIT

APP_PORT="${APP_PORT:-8099}"
SERVICE_USER="${SERVICE_USER:-www-data}"
SERVICE_NAME="${SERVICE_NAME:-zupu}"
SITE_NAME="${SITE_NAME:-祖谱}"

SUDO=""
if [ "$(id -u)" -ne 0 ]; then SUDO="sudo -n"; fi

echo "==> 部署目录: $DEPLOY_PATH | 端口: $APP_PORT | 服务: $SERVICE_NAME | 运行用户: $SERVICE_USER"

# 运行用户不存在就自动建一个系统用户（CentOS/Alibaba Cloud Linux 等没有
# www-data；想复用已有用户（如 nginx）就设 SERVICE_USER 变量）。
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
    echo "==> 系统用户 $SERVICE_USER 不存在，自动创建（可用 SERVICE_USER 参数指定已有用户）"
    if $SUDO useradd --system --shell /usr/sbin/nologin -M "$SERVICE_USER" 2>/dev/null; then
        :
    elif $SUDO adduser -r -s /sbin/nologin "$SERVICE_USER" 2>/dev/null; then
        :
    else
        echo "!! 创建用户 $SERVICE_USER 失败：请手动创建，或用 SERVICE_USER 指定已有用户" >&2
        exit 1
    fi
fi
# systemd 单元里 Group= 与用户同名，确保同名组也存在（部分发行版 useradd 不建组）
if ! getent group "$SERVICE_USER" >/dev/null 2>&1 && ! grep -q "^$SERVICE_USER:" /etc/group 2>/dev/null; then
    $SUDO groupadd --system "$SERVICE_USER" \
        || { echo "!! 创建同名用户组 $SERVICE_USER 失败" >&2; exit 1; }
fi

# 1. Python 虚拟环境 + 依赖
cd "$DEPLOY_PATH"
if [ ! -x .venv/bin/python ]; then
    echo "==> 创建虚拟环境 .venv"
    if ! python3 -m venv .venv; then
        echo "!! 创建 venv 失败：请在服务器安装 python3 与 python3-venv（Debian/Ubuntu: apt install -y python3-venv）" >&2
        exit 1
    fi
fi
echo "==> 安装 Python 依赖"
.venv/bin/pip install --upgrade pip -q
.venv/bin/pip install -r requirements.txt -q

# 2. 写 .env（0600，每次部署以 Actions 参数为准，覆盖旧值）
#    umask 只作用于这段子 shell，避免影响后面 mkdir 建出 700 的目录。
#    注意：子 shell 里不能用「[ -n x ] && echo」的写法，条件不成立时整段
#    子 shell 返回非零，set -e 会直接中止部署，所以统一用 if。
(
    umask 077
    {
        echo "FLASK_HOST=0.0.0.0"
        echo "FLASK_PORT=$APP_PORT"
        echo "FLASK_DEBUG=0"
        echo "SECRET_KEY=$SECRET_KEY"
        if [ -n "${SESSION_LIFETIME:-}" ]; then
            echo "SESSION_LIFETIME=$SESSION_LIFETIME"
        fi
        echo "SITE_NAME=$SITE_NAME"
        if [ -n "${ADMIN_STATS_KEY:-}" ]; then
            echo "ADMIN_STATS_KEY=$ADMIN_STATS_KEY"
        fi
        if [ -n "${FORWARDED_ALLOW_IPS:-}" ]; then
            echo "FORWARDED_ALLOW_IPS=$FORWARDED_ALLOW_IPS"
        fi
        if [ -n "${COS_DOWNLOAD_BASE:-}" ]; then
            echo "COS_DOWNLOAD_BASE=$COS_DOWNLOAD_BASE"
        fi
        if [ -n "${GITHUB_REPO_URL:-}" ]; then
            echo "GITHUB_REPO_URL=$GITHUB_REPO_URL"
        fi
    } > .env
)
$SUDO chown "$SERVICE_USER:$SERVICE_USER" .env
chmod 600 .env

# 3. 数据与运行时目录归属服务用户（SQLite 数据库在这里，首次启动自动建库导种子；
#    var/acme 供 acme.sh webroot 模式存放 ACME 挑战文件）。
#    var 与 var/acme 必须可被 nginx worker 进入（走 SELinux 前先保证 Unix 权限 755）
mkdir -p data var var/acme
chmod 755 var var/acme
$SUDO chown -R "$SERVICE_USER:$SERVICE_USER" data var

# 4. 安装 / 更新 systemd 服务（从仓库模板生成，路径与用户按参数替换）
UNIT="/etc/systemd/system/$SERVICE_NAME.service"
sed -e "s|/opt/genealogy-web|$DEPLOY_PATH|g" -e "s|www-data|$SERVICE_USER|g" \
    deploy/zupu.service | $SUDO tee "$UNIT" > /dev/null
$SUDO systemctl daemon-reload
$SUDO systemctl enable "$SERVICE_NAME.service" > /dev/null
echo "==> 重启服务 $SERVICE_NAME"
$SUDO systemctl restart "$SERVICE_NAME.service"

# 5. nginx 反向代理 + HTTPS（从仓库模板生成：替换 server_name / 端口 / 部署路径）
#    NGINX_MANAGE=0 或 NGINX_SERVER_NAME 为空则跳过，交给你的 nginx 自己管理。
if [ "${NGINX_MANAGE:-1}" = "1" ] && [ -n "${NGINX_SERVER_NAME:-}" ] && command -v nginx >/dev/null 2>&1; then
    NGINX_DOMAIN="${NGINX_SERVER_NAME%% *}"
    CERT_LIVE="/etc/letsencrypt/live/$NGINX_DOMAIN"

    # 生成并安装配置文件：部署目录下的 deploy/zupu.conf 一份模板，
    # HTTP + HTTPS 都在里面；证书缺失时裁掉 HTTPS 段（否则 nginx -t 会失败）
    render_and_install() {
        local tmp raw
        tmp="$(mktemp)"
        raw="$tmp.raw"
        sed -E -e "s|^[[:space:]]*server_name[[:space:]].*;|    server_name $NGINX_SERVER_NAME;|" \
            -e "s|127.0.0.1:8099|127.0.0.1:$APP_PORT|" \
            -e "s|/opt/genealogy-web|$DEPLOY_PATH|g" \
            -e "s|/etc/letsencrypt/live/zupu.mugbya.com|/etc/letsencrypt/live/$NGINX_DOMAIN|g" \
            deploy/zupu.conf > "$raw"
        if [ -f "$CERT_LIVE/fullchain.pem" ] && [ -f "$CERT_LIVE/privkey.pem" ]; then
            keep_https=1; skip_redirect=0; skip_proxy=1
        else
            keep_https=0; skip_redirect=1; skip_proxy=0
        fi
        awk -v keep_https="$keep_https" -v skip_redirect="$skip_redirect" -v skip_proxy="$skip_proxy" '
            /^[[:space:]]*# BEGIN HTTPS$/        { in_https = 1; next }
            /^[[:space:]]*# END HTTPS$/          { in_https = 0; next }
            /^[[:space:]]*# BEGIN SSL-REDIRECT$/ { in_redirect = 1; next }
            /^[[:space:]]*# END SSL-REDIRECT$/   { in_redirect = 0; next }
            /^[[:space:]]*# BEGIN HTTP-PROXY$/   { in_proxy = 1; next }
            /^[[:space:]]*# END HTTP-PROXY$/     { in_proxy = 0; next }
            in_https && !keep_https      { next }
            in_redirect && skip_redirect { next }
            in_proxy && skip_proxy       { next }
            { print }
        ' "$raw" > "$tmp"
        rm -f "$raw"
        if [ -d /etc/nginx/sites-enabled ]; then
            # Debian/Ubuntu
            $SUDO install -m 644 "$tmp" /etc/nginx/sites-available/zupu.conf
            $SUDO ln -sf /etc/nginx/sites-available/zupu.conf /etc/nginx/sites-enabled/zupu.conf
        else
            # CentOS / RHEL / 阿里云 Linux
            $SUDO install -m 644 "$tmp" /etc/nginx/conf.d/zupu.conf
        fi
        rm -f "$tmp"
    }

    reload_nginx() {
        if ! $SUDO nginx -t; then
            echo "!! nginx 配置校验失败，未重载，旧配置继续生效（检查 /etc/nginx 下的其他站点配置是否冲突）" >&2
            exit 1
        fi
        $SUDO systemctl reload nginx 2>/dev/null || $SUDO systemctl restart nginx
    }

    echo "==> 生成 nginx 配置（server_name: $NGINX_SERVER_NAME）"
    render_and_install

    # SELinux Enforcing 时 nginx 读 /opt 下的静态文件/ACME 挑战文件会被拒。
    # 静态目录 chcon 即可；ACME 目录 acme.sh 每次会新建文件，必须配 fcontext
    # 规则（新文件才按路径继承 httpd 标签），否则新写的挑战文件仍被打成 usr_t。
    if command -v getenforce >/dev/null 2>&1 && [ "$(getenforce 2>/dev/null)" = "Enforcing" ]; then
        $SUDO chcon -R -t httpd_sys_content_t "$DEPLOY_PATH/web/static" 2>/dev/null || true
        if command -v semanage >/dev/null 2>&1; then
            $SUDO semanage fcontext -a -t httpd_sys_content_t "$DEPLOY_PATH/var/acme(/.*)?" 2>/dev/null \
                || $SUDO semanage fcontext -m -t httpd_sys_content_t "$DEPLOY_PATH/var/acme(/.*)?" 2>/dev/null \
                || true
            $SUDO restorecon -Rv "$DEPLOY_PATH/var/acme" >/dev/null 2>&1 || true
        else
            echo "!! 未安装 semanage（policycoreutils-python-utils），" \
                 "SELinux Enforcing 下 acme.sh webroot 可能 403；可改用 acme.sh --nginx 模式" >&2
        fi
    fi

    echo "==> 校验并重载 nginx"
    reload_nginx

    # ACME 挑战路径自检：写探测文件 → 走 nginx 请求 → 清理（验证 webroot 模式可用）
    ACME_DIR="$DEPLOY_PATH/var/acme/.well-known/acme-challenge"
    mkdir -p "$ACME_DIR"
    chmod 755 "$DEPLOY_PATH/var/acme" "$ACME_DIR" 2>/dev/null || true
    ACME_PROBE="zupu-deploy-probe-$$"
    printf '%s' "$ACME_PROBE" > "$ACME_DIR/$ACME_PROBE"
    chmod 644 "$ACME_DIR/$ACME_PROBE"
    if NGINX_HOST="$NGINX_DOMAIN" ACME_PROBE="$ACME_PROBE" .venv/bin/python - <<'PY'
import os, sys, urllib.request
url = "http://127.0.0.1/.well-known/acme-challenge/%s" % os.environ["ACME_PROBE"]
req = urllib.request.Request(url, headers={"Host": os.environ["NGINX_HOST"]})
try:
    body = urllib.request.urlopen(req, timeout=5).read().decode("utf-8", "ignore")
except Exception as exc:
    print("ACME 路径探测失败:", exc, file=sys.stderr)
    sys.exit(1)
sys.exit(0 if os.environ["ACME_PROBE"] in body else 1)
PY
    then
        echo "==> ACME 挑战路径自检通过"
    else
        echo "!! ACME 挑战路径不可用：acme.sh webroot 模式会 404/403（检查 SELinux 标签与目录权限）" >&2
    fi
    rm -f "$ACME_DIR/$ACME_PROBE"

    # 证书缺失：有 certbot 就自动为域名签发（此时 80 端口已指向本站，签发需要它可达）。
    # certbot 会修改 nginx 配置做验证，签完再按模板重新生成 + 重载。
    if [ ! -f "$CERT_LIVE/fullchain.pem" ]; then
        if command -v certbot >/dev/null 2>&1; then
            echo "==> 申请 HTTPS 证书: $NGINX_DOMAIN"
            if [ -n "${CERTBOT_EMAIL:-}" ]; then
                CERTBOT_MAIL_ARGS=(-m "$CERTBOT_EMAIL")
            else
                echo "!! 未设置 CERTBOT_EMAIL，证书将不带邮箱注册（建议设置该变量以收到证书到期提醒）"
                CERTBOT_MAIL_ARGS=(--register-unsafely-without-email)
            fi
            if $SUDO certbot certonly --nginx -n --agree-tos "${CERTBOT_MAIL_ARGS[@]}" \
                    --deploy-hook 'systemctl reload nginx' \
                    -d "$NGINX_DOMAIN" --keep-until-expiring; then
                echo "==> 证书已签发，重新生成配置（含 HTTPS）并重载"
                render_and_install
                reload_nginx
            else
                echo "!! 证书签发失败：确认 80 端口可从公网访问、域名 DNS 已解析到本机，暂时只启用 HTTP" >&2
            fi
        else
            echo "!! 未安装 certbot，暂时只启用 HTTP；可手动签发：certbot --nginx -d $NGINX_DOMAIN"
        fi
    else
        echo "==> 已有 HTTPS 证书: $CERT_LIVE"
    fi
else
    if [ "${NGINX_MANAGE:-1}" = "1" ]; then
        if [ -n "${NGINX_SERVER_NAME:-}" ]; then
            echo "!! 未找到 nginx，跳过反向代理配置（可设 NGINX_MANAGE=0 或自行安装 nginx）" >&2
        fi
    else
        echo "==> NGINX_MANAGE=0，跳过 nginx 配置管理"
    fi
fi

# 6. 健康检查（首次启动要建库/导种子/加载 ip2region，多等一会；用 python 探测，服务器无需装 curl）
echo "==> 等待服务就绪"
for _ in $(seq 1 20); do
    if APP_PORT="$APP_PORT" .venv/bin/python - <<'PY'
import os, sys, urllib.request
try:
    urllib.request.urlopen("http://127.0.0.1:%s/" % os.environ["APP_PORT"], timeout=3)
except Exception:
    sys.exit(1)
sys.exit(0)
PY
    then
        # 配置了 nginx 就顺带验证一遍「域名 → nginx → 应用」整条链路，
        # 并检查返回页面确实是本站（防止 server_name 没匹配、落到别的默认站点）
        if [ "${NGINX_MANAGE:-1}" = "1" ] && [ -n "${NGINX_SERVER_NAME:-}" ] && command -v nginx >/dev/null 2>&1; then
            NGINX_HOST="${NGINX_SERVER_NAME%% *}"
            if ! NGINX_HOST="$NGINX_HOST" SITE_NAME="$SITE_NAME" .venv/bin/python - <<'PY'
import os, sys, http.client

conn = http.client.HTTPConnection("127.0.0.1", timeout=5)
conn.request("GET", "/", headers={"Host": os.environ["NGINX_HOST"]})
resp = conn.getresponse()
status = resp.status
location = resp.getheader("Location") or ""
body = resp.read().decode("utf-8", "ignore")
conn.close()
# 启用 HTTPS 后 80 会 301 到 https://<域名>，这也算正常
if status in (301, 308) and location.startswith("https://" + os.environ["NGINX_HOST"]):
    sys.exit(0)
if status != 200:
    print("nginx 探测失败: HTTP", status, file=sys.stderr)
    sys.exit(1)
if os.environ["SITE_NAME"] not in body:
    print("nginx 探测失败: 返回页面不是本站（server_name 未匹配到本配置）", file=sys.stderr)
    sys.exit(1)
sys.exit(0)
PY
            then
                echo "!! 通过 nginx 访问失败，检查 nginx 配置与 NGINX_SERVER_NAME 是否与访问域名一致" >&2
                exit 1
            fi
        fi
        echo "==> 部署完成，服务已就绪: http://127.0.0.1:$APP_PORT/"
        exit 0
    fi
    sleep 2
done

echo "!! 健康检查失败，最近日志：" >&2
$SUDO journalctl -u "$SERVICE_NAME.service" -n 60 --no-pager >&2 || true
exit 1
