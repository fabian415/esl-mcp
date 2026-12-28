# 在 Linux 安裝 esl-mcp 並接到 OpenAI ChatGPT

本文件說明如何在一台 Linux 主機上安裝 esl-mcp，透過 HTTPS 提供給 ChatGPT 使用。

> **重要：esl-mcp 目前沒有 OAuth 登入。** ChatGPT 自訂 MCP server 只支援 OAuth 或「不驗證」。
> 在 esl-mcp 加上 OAuth 之前，本文件只適用於**測試**：用專用的 ESL 測試帳號、不開刪除功能、網址加上隨機密碼路徑，並且測完就關閉。
> 正式上線前必須先完成 OAuth（見第 9 節）。

## 1. 架構

```
ChatGPT（OpenAI 雲端）
   │  HTTPS  https://mcp.example.com/<隨機路徑>/mcp
   ▼
nginx（TLS、只轉送秘密路徑）
   │  http://127.0.0.1:8766/mcp
   ▼
esl-mcp（systemd 服務，只聽本機）
   │  HTTP(S)
   ▼
ESL server（/esl/v1/...）
```

- ChatGPT 是從 OpenAI 的雲端連進來，所以這台主機必須能**從網際網路**以 HTTPS 連到。
- 這台主機也必須連得到 ESL server，並且能連到 `fonts.google.com`、`fonts.gstatic.com`（Google Fonts 工具用；不需要可關閉，見第 4 節）。

## 2. 準備

| 項目 | 需求 |
|---|---|
| 作業系統 | Ubuntu 22.04 / 24.04，或 RHEL / Rocky 9 |
| Python | 3.10 以上 |
| 網域與憑證 | 一個指向這台主機的網域，例如 `mcp.example.com`；用 Let's Encrypt 或公司憑證 |
| 防火牆 | 對外開 443；對內連 ESL server；對外連 Google Fonts（選用） |
| ESL 帳號 | **另開一個給 AI 用的帳號**，不要用 root。只給讀取、新增 template、上傳商品資料與圖片的權限 |
| ChatGPT | 帳號內看得到 **Add custom MCP server**（企業版由管理員在 Admin console 建立） |
| 資安同意 | template、商品資料和預覽圖會傳到 OpenAI，需要先取得公司同意 |

## 3. 安裝 esl-mcp

```bash
# 套件
sudo apt update && sudo apt install -y python3 python3-venv python3-pip nginx          # Ubuntu
# sudo dnf install -y python3 python3-pip nginx                                        # RHEL / Rocky

# 專用的系統帳號與資料夾
sudo useradd --system --home /opt/esl-mcp --shell /usr/sbin/nologin esl-mcp
sudo mkdir -p /opt/esl-mcp /var/lib/esl-mcp /etc/esl-mcp /srv/esl-mcp/images
```

把原始碼複製到主機上（esl-mcp 目前沒有 git repo，從開發機打包）。打包時排除 `.venv`、`evals/out`、`__pycache__`：

```bash
# 在開發機（Git Bash）
cd /e/workspace/esl-mcp
tar --exclude=.venv --exclude=evals/out --exclude=__pycache__ -czf esl-mcp.tar.gz src pyproject.toml README.md
scp esl-mcp.tar.gz <user>@<linux 主機>:/tmp/
```

> 打包前請先確認 README.md 裡**沒有真實帳號密碼**（目前「部署到 Claude Code」那一段有 root 密碼，要先改成佔位符號），否則不要放進壓縮檔。

```bash
# 在 Linux 主機
sudo tar -xzf /tmp/esl-mcp.tar.gz -C /opt/esl-mcp
sudo python3 -m venv /opt/esl-mcp/.venv
sudo /opt/esl-mcp/.venv/bin/pip install --upgrade pip
sudo /opt/esl-mcp/.venv/bin/pip install /opt/esl-mcp
sudo chown -R esl-mcp:esl-mcp /opt/esl-mcp /var/lib/esl-mcp /srv/esl-mcp
/opt/esl-mcp/.venv/bin/esl-mcp --help        # 應該列出 --transport、--host、--port
```

## 4. 設定

建立 `/etc/esl-mcp/esl-mcp.env`，只有 root 和服務帳號讀得到：

```bash
sudo tee /etc/esl-mcp/esl-mcp.env >/dev/null <<'EOF'
ESL_BASE_URL=http://<ESL server 位址>
ESL_USERNAME=<AI 專用帳號>
ESL_PASSWORD=<密碼>
# 只能新增，不能覆蓋既有 template；不開刪除工具
ESL_WRITE=create
ESL_DELETE=off
# 字型與暫存
ESL_CACHE_DIR=/var/lib/esl-mcp
# load_image / request_upload_images 只能讀這個資料夾（務必設定）
ESL_IMAGE_DIRS=/srv/esl-mcp/images
# 主機不能上網找 Google Fonts 時改成 off
ESL_GOOGLE_FONTS=on
# ESL server 用自簽憑證時才設 false
ESL_VERIFY_TLS=true
EOF
sudo chown root:esl-mcp /etc/esl-mcp/esl-mcp.env
sudo chmod 640 /etc/esl-mcp/esl-mcp.env
```

| 變數 | 說明 |
|---|---|
| `ESL_WRITE` | `off` 完全唯讀；`create` 只能新增（建議）；`update` 允許覆蓋 |
| `ESL_DELETE` | `on` 才出現刪除工具。**接 ChatGPT 測試時請保持 off** |
| `ESL_IMAGE_DIRS` | 沒設定時，圖片工具可以讀主機上任何路徑。對外服務**一定要設** |
| `ESL_CONFIRM_TTL_SEC` | 確認碼有效秒數，預設 600 |

> 注意：`load_image` 和 `request_upload_images` 讀的是**這台 Linux 主機**上的檔案，不是使用者在 ChatGPT 上傳的圖片。要用圖片，先把檔案放到 `/srv/esl-mcp/images/`。

## 5. 建立 systemd 服務

```bash
sudo tee /etc/systemd/system/esl-mcp.service >/dev/null <<'EOF'
[Unit]
Description=ESL MCP Server (streamable HTTP)
After=network-online.target
Wants=network-online.target

[Service]
User=esl-mcp
Group=esl-mcp
EnvironmentFile=/etc/esl-mcp/esl-mcp.env
ExecStart=/opt/esl-mcp/.venv/bin/esl-mcp --transport streamable-http --host 127.0.0.1 --port 8766
Restart=on-failure
RestartSec=5
# 基本強化
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/esl-mcp
ReadOnlyPaths=/srv/esl-mcp/images

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now esl-mcp
sudo systemctl status esl-mcp --no-pager
```

- **只能跑一個行程**：確認碼存在記憶體裡，不要開多個 worker 或多台負載平衡。重新啟動後，尚未確認的確認碼會失效，請使用者重新要求即可。
- 一定要聽 `127.0.0.1`，只透過 nginx 對外。

本機檢查（應該回 `200`）：

```bash
curl -s -o /dev/null -w '%{http_code}\n' \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"check","version":"1"}}}' \
  http://127.0.0.1:8766/mcp
```

## 6. nginx 與 HTTPS

先申請憑證（申請時 nginx 要先停下，讓 certbot 使用 80 port；用公司憑證則跳過，並把下面的憑證路徑改成公司憑證的位置）：

```bash
sudo apt install -y certbot          # RHEL / Rocky：sudo dnf install -y certbot
sudo systemctl stop nginx
sudo certbot certonly --standalone -d mcp.example.com
```

再產生一段隨機路徑，當作網址裡的密碼（測試期間用）：

```bash
openssl rand -hex 24        # 例如 3f9c...，以下寫成 <SECRET>
```

```bash
sudo tee /etc/nginx/conf.d/esl-mcp.conf >/dev/null <<'EOF'
server {
    listen 80;
    server_name mcp.example.com;
    location / { return 301 https://$host$request_uri; }
}

server {
    listen 443 ssl;
    server_name mcp.example.com;

    ssl_certificate     /etc/letsencrypt/live/mcp.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/mcp.example.com/privkey.pem;

    # 不記錄網址，避免秘密路徑出現在 access log
    access_log off;

    # 只有秘密路徑會轉給 esl-mcp，其他一律 404
    location = /<SECRET>/mcp {
        proxy_pass http://127.0.0.1:8766/mcp;
        proxy_http_version 1.1;

        # 必要：esl-mcp 聽 127.0.0.1 時，只接受 Host 為 localhost 的請求，
        # 帶公開網域會回 421 Invalid Host header
        proxy_set_header Host 127.0.0.1:8766;

        proxy_set_header Connection "";
        proxy_buffering off;            # 串流回應不能被緩衝
        proxy_cache off;
        proxy_read_timeout 600s;        # 預覽、字型下載可能較久
        proxy_send_timeout 600s;
        client_max_body_size 20m;
    }

    location / { return 404; }
}
EOF
```

檢查設定並啟動：

```bash
sudo nginx -t && sudo systemctl enable --now nginx
```

從外部檢查（應該回 `200`；不帶秘密路徑應該是 `404`）：

```bash
curl -s -o /dev/null -w '%{http_code}\n' \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"check","version":"1"}}}' \
  https://mcp.example.com/<SECRET>/mcp
curl -s -o /dev/null -w '%{http_code}\n' https://mcp.example.com/mcp
```

也可以用 MCP Inspector 確認工具清單：

```bash
npx @modelcontextprotocol/inspector
# Transport 選 Streamable HTTP，URL 填 https://mcp.example.com/<SECRET>/mcp，按 Connect → List Tools
```

## 7. 在 ChatGPT 新增

個人帳號：

1. 用瀏覽器開 `https://chatgpt.com/plugins`。
2. 按「＋」，選 **Add custom MCP server**。
3. 填名稱（例如 `ESL Template`）和說明。
4. **Connection** 填 `https://mcp.example.com/<SECRET>/mcp`。
5. **Authentication** 選 **No authentication**（esl-mcp 目前沒有 OAuth）。
6. 看完風險提示，按 **I understand and want to continue**，再按 **Create**。
7. 安裝這個 plugin。

企業或團隊工作區：由管理員到 **Admin console → Plugins → Add → Create MCP plugin** 建立，並設定誰可以使用。

> 不想開放防火牆時，ChatGPT 也提供 **Secure MCP Tunnel**（第 4 步選 Tunnel），設定方式請依 OpenAI 文件。

## 8. 使用與驗證

在對話框輸入 `@`，選這個 plugin，依序試：

```
@ESL Template 列出所有面板型號和可用顏色
```
```
@ESL Template 用 AI-Demo-Grocery 做一個 2.9 吋黑白紅的價格標，價格用紅色大字，先給我看預覽，不要存檔
```
```
@ESL Template 把剛剛的 template 存成 AI-ChatGPT-Test
```

應該看到的行為：

- `list_*`、`validate_template`、`compose_template`、`request_*` 都標成唯讀，ChatGPT 會直接執行。
- `confirm_action` 不是唯讀，ChatGPT 會另外跳出確認視窗。所以存檔前會有兩道關卡：模型先問你，再由 ChatGPT 確認。
- **預覽圖要實際確認**：OpenAI 文件沒有說明工具能不能回傳圖片。如果 ChatGPT 看不到預覽圖，模型就無法「看圖自己修」，請回報。

esl-mcp 改版後：在主機上重新安裝並 `sudo systemctl restart esl-mcp`，再到 ChatGPT 的 plugin 設定頁按重新整理，才會讀到新的工具和說明。

## 9. 正式上線前必須完成

| 項目 | 原因 |
|---|---|
| **OAuth 登入** | 「不驗證」加秘密路徑只是權宜做法：網址外流就等於帳號外流。esl-mcp 需要加上 OAuth（接公司的 Entra ID、Keycloak 或 Auth0），ChatGPT 端改選 OAuth |
| **圖片來源** | 讓圖片工具也能接受圖片網址或直接傳入的圖片資料，ChatGPT 使用者才能用自己上傳的圖 |
| **server 說明前 512 字** | OpenAI 建議前 512 字要能單獨看懂；需把「先檢查、存檔前要經使用者同意」移到最前面 |
| **使用者稽核** | 所有 ChatGPT 使用者共用一個 ESL 帳號；接上 OAuth 後，可在稽核記錄寫下是誰操作 |

## 10. 維運

```bash
sudo journalctl -u esl-mcp -f                       # 即時記錄
sudo journalctl -u esl-mcp | grep esl_mcp.audit     # 存檔、上傳、刪除的稽核記錄
sudo systemctl restart esl-mcp                      # 修改 /etc/esl-mcp/esl-mcp.env 後
```

- **更新版本**：重新打包、解壓到 `/opt/esl-mcp`，執行 `sudo /opt/esl-mcp/.venv/bin/pip install --force-reinstall --no-deps /opt/esl-mcp`，再重新啟動。
- **刪除備份**：如果開了 `ESL_DELETE=on`，刪除前的備份在 `/var/lib/esl-mcp/deleted/`。
- **停用**：`sudo systemctl disable --now esl-mcp`，並在 ChatGPT 移除這個 plugin。測試結束請務必停用，或換掉秘密路徑。

## 11. 常見問題

| 症狀 | 原因與處理 |
|---|---|
| ChatGPT 顯示連不上 | 網址少了結尾的 `/mcp`；或防火牆沒開 443；或憑證無效 |
| `421 Invalid Host header` | nginx 沒有 `proxy_set_header Host 127.0.0.1:8766;` |
| 回應卡住或很久才出來 | nginx 沒有 `proxy_buffering off;` |
| `502 Bad Gateway` | esl-mcp 沒在跑：`systemctl status esl-mcp`、`journalctl -u esl-mcp` |
| 工具回 ESL 登入錯誤 | 檢查 `ESL_BASE_URL`、帳號密碼；在主機上 `curl -u <帳號>:<密碼> <ESL_BASE_URL>/esl/v1/fonts` |
| 搜尋字型失敗 | 主機連不到 Google Fonts；改 `ESL_GOOGLE_FONTS=off` 或開放對外連線 |
| 讀不到圖片 | 檔案不在 `ESL_IMAGE_DIRS` 指定的資料夾內 |
| ChatGPT 沒出現新工具 | 到 plugin 設定頁按重新整理 |

參考：OpenAI〈Add custom MCP server〉https://developers.openai.com/api/docs/guides/developer-mode
