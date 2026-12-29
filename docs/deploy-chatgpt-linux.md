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

- 上圖是有網域的做法（第 6.1 節）。沒有網域時，用 Microsoft Dev Tunnels 提供 HTTPS 網址，再轉給只聽本機的 nginx（第 6.2 節）。
- ChatGPT 是從 OpenAI 的雲端連進來，所以必須有一個能**從網際網路**以 HTTPS 連到的網址。
- 這台主機也必須連得到 ESL server，並且能連到 `fonts.google.com`、`fonts.gstatic.com`（Google Fonts 工具用；不需要可關閉，見第 4 節）。

## 2. 準備

| 項目 | 需求 |
|---|---|
| 作業系統 | Ubuntu 22.04 / 24.04，或 RHEL / Rocky 9 |
| Python | 3.10 以上 |
| 網域與憑證 | 一個指向這台主機的網域，例如 `mcp.example.com`；用 Let's Encrypt 或公司憑證。**沒有網域時不需要**，改用第 6.2 節的 Dev Tunnels |
| 防火牆 | 開放外部連入 443（用 Dev Tunnels 則不用，但主機要能對外連線）；對內連 ESL server；對外連 Google Fonts（選用） |
| ESL 帳號 | **另開一個給 AI 用的帳號**，不要用 root。只給讀取、新增 template、上傳商品資料與圖片的權限 |
| ChatGPT | 帳號內看得到 **Add custom MCP server**（企業版由管理員在 Admin console 建立） |
| 資安同意 | template、商品資料和預覽圖會傳到 OpenAI，需要先取得公司同意 |

## 3. 安裝 esl-mcp

```bash
# 套件
sudo apt update && sudo apt install -y python3 python3-venv python3-pip git nginx      # Ubuntu
# sudo dnf install -y python3 python3-pip git nginx                                    # RHEL / Rocky

# 專用的系統帳號與資料夾
sudo useradd --system --home /var/lib/esl-mcp --shell /usr/sbin/nologin esl-mcp
sudo mkdir -p /var/lib/esl-mcp /etc/esl-mcp /srv/esl-mcp/images
```

從 GitHub 下載原始碼並安裝到 `/home/advantech/workspace/esl-mcp`（主機要能連到 `github.com` 和 `pypi.org`）。以 `advantech` 帳號執行，clone 和 pip 都**不要加 sudo**；已經 clone 過就跳過第一行：

```bash
git clone https://github.com/fabian415/esl-mcp.git /home/advantech/workspace/esl-mcp
cd /home/advantech/workspace/esl-mcp
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install .
sudo chown -R esl-mcp:esl-mcp /var/lib/esl-mcp /srv/esl-mcp
.venv/bin/esl-mcp --help        # 應該列出 --transport、--host、--port
```

> 程式資料夾維持 `advantech` 擁有。服務仍以專用帳號 `esl-mcp` 執行，它只需要讀取程式，第 5 節的 systemd 設定會單獨開放這個資料夾給它，**不需要** `chmod` 家目錄。
>
> 帳號密碼只寫在第 4 節的 `/etc/esl-mcp/esl-mcp.env`，不要寫進 repo 裡的任何檔案。

## 4. 設定

建立 `/etc/esl-mcp/esl-mcp.env`，只有 root 和服務帳號讀得到：

```bash
sudo tee /etc/esl-mcp/esl-mcp.env >/dev/null <<'EOF'
ESL_BASE_URL=http://172.22.20.203
ESL_USERNAME=root
ESL_PASSWORD=P@ssw0rd
# 只能新增，不能覆蓋既有 template；不開刪除工具
ESL_WRITE=update
ESL_DELETE=off
# 字型與暫存
ESL_CACHE_DIR=/var/lib/esl-mcp
# load_image / request_upload_images 只能讀這個資料夾（務必設定）
ESL_IMAGE_DIRS=/srv/esl-mcp/images
# 主機不能上網找 Google Fonts 時改成 off
ESL_GOOGLE_FONTS=on
# ESL server 用自簽憑證時才設 false
ESL_VERIFY_TLS=true
# 對外網址，用來產生預覽圖連結。第 6 節取得網址後再填，不可包含秘密路徑
#ESL_PUBLIC_URL=https://mcp.example.com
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
| `ESL_PUBLIC_URL` | 對外網址，只填 `https://主機名稱`。設定後才會產生預覽圖連結（第 6.3 節） |
| `ESL_PREVIEW_TTL_SEC` | 預覽圖連結有效秒數，預設 1800（30 分鐘） |

> 注意：`load_image` 和 `request_upload_images` 讀的是**這台 Linux 主機**上的檔案（放在 `/srv/esl-mcp/images/`）。使用者在 ChatGPT 附加的圖片由 `load_attached_image` 接收，不用放到主機上，見第 8.1 節。主機要能以 HTTPS 對外連線才能下載附圖。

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
ExecStart=/home/advantech/workspace/esl-mcp/.venv/bin/esl-mcp --transport streamable-http --host 127.0.0.1 --port 8766
Restart=on-failure
RestartSec=5
# 基本強化
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
# 程式放在 /home 底下：隱藏整個 /home，只以唯讀開放程式資料夾
# （改成 ProtectHome=true 會讓服務無法啟動）
ProtectHome=tmpfs
BindReadOnlyPaths=/home/advantech/workspace/esl-mcp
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

## 6. 對外提供 HTTPS

兩種做法**擇一**：

| 做法 | 適用情況 |
|---|---|
| 6.1 nginx + 自己的網域 | 有網域指向這台主機，外部連得到 443，且 80、443 沒有被其他程式占用 |
| 6.2 Microsoft Dev Tunnels | 沒有網域、主機只有內網 IP，或 80、443 已被占用。**只適合暫時測試** |

### 6.1 有網域：nginx 與憑證

以下的 `mcp.example.com` 是範例，**要換成自己的網域**，直接照抄會申請憑證失敗。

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

    # MCP 只接受秘密路徑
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

    # 預覽圖連結：網址是隨機碼，過期就失效
    location /preview/ {
        proxy_pass http://127.0.0.1:8766/preview/;
        proxy_set_header Host 127.0.0.1:8766;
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

### 6.2 沒有網域：Microsoft Dev Tunnels（測試用）

```
ChatGPT ──HTTPS──▶ Dev Tunnels（Microsoft 雲端）──▶ nginx 127.0.0.1:8088（檢查秘密路徑）──▶ esl-mcp 127.0.0.1:8766
```

由主機主動往外連，所以不需要網域、憑證，也不用開放外部連入。需要一個 Microsoft（公司或個人）或 GitHub 帳號。

> **先取得 IT 或資安同意**：這會讓外部連進公司內網的服務。ChatGPT 無法用你的帳號登入 Dev Tunnels，所以必須開放匿名連線，**知道完整網址的人都能使用**，只靠秘密路徑保護。

**步驟 1：nginx 只聽本機 8088，並檢查秘密路徑**

```bash
SECRET=$(openssl rand -hex 24)
sudo tee /etc/nginx/conf.d/esl-mcp.conf >/dev/null <<EOF
server {
    listen 127.0.0.1:8088;
    access_log off;

    # MCP 只接受秘密路徑
    location = /$SECRET/mcp {
        proxy_pass http://127.0.0.1:8766/mcp;
        proxy_http_version 1.1;
        proxy_set_header Host 127.0.0.1:8766;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
        client_max_body_size 16m;
    }

    # 預覽圖連結：網址是隨機碼，過期就失效
    location /preview/ {
        proxy_pass http://127.0.0.1:8766/preview/;
        proxy_set_header Host 127.0.0.1:8766;
    }

    location / { return 404; }
}
EOF
sudo rm -f /etc/nginx/sites-enabled/default     # Ubuntu 預設網站會占用 80；這只是連結，原檔在 sites-available
sudo nginx -t && sudo systemctl enable nginx && sudo systemctl restart nginx
echo "秘密路徑：/$SECRET/mcp"                    # 記下來，以下寫成 <SECRET>
```

> 不要把 tunnel 直接接到 8766，否則會失去秘密路徑的保護。
秘密路徑：/308d4ab2d85ea72876da208d800c389a08c3fdef5867b5e4/mcp

**步驟 2：安裝 devtunnel 並登入**（用一般帳號，不要加 sudo）

```bash
curl -sL https://aka.ms/DevTunnelCliInstall | bash
source ~/.bashrc
devtunnel user login -d          # 在任一台電腦的瀏覽器輸入代碼；用 GitHub 帳號則是 devtunnel user login -g -d
```

**步驟 3：建立 tunnel**（只要做一次，之後網址固定）

```bash
devtunnel create -a                              # -a：允許匿名連線。記下顯示的 tunnel ID
devtunnel port create -p 8088 --protocol http
devtunnel show                                   # 確認 tunnel ID 和 port 8088
```

```
Tunnel ID             : giant-field-z4mtl3r.jpe1
Description           : 
Labels                : 
Access control        : {+Anonymous [connect]}
Host connections      : 0
Client connections    : 0
Current upload rate   : 0 MB/s (limit: 20 MB/s)
Current download rate : 0 MB/s (limit: 20 MB/s)
Tunnel Expiration     : 30 days
```
**步驟 4：啟動**

```bash
devtunnel host <TUNNEL_ID>       # 一定要帶 ID，否則可能會建立臨時 tunnel，網址就變了
devtunnel host giant-field-z4mtl3r.jpe1
```

畫面會顯示像 `https://<TUNNEL_ID>-8088.<區域>.devtunnels.ms` 的網址。視窗要保持開啟，按 `Ctrl+C` 就會斷線。

**步驟 5：檢查**（另開一個終端機）

```bash
curl -N -i --max-time 20 \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"check","version":"1"}}}' \
  https://<TUNNEL_ID>-8088.<區域>.devtunnels.ms/<SECRET>/mcp
```

```bash
curl -N -i --max-time 20 \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"check","version":"1"}}}' \
  https://3xlxr9tk-8088.jpe1.devtunnels.ms/308d4ab2d85ea72876da208d800c389a08c3fdef5867b5e4/mcp
```

應該馬上看到 `200` 和一行 `data: {...}`；拿掉 `<SECRET>` 應該是 `404`。Dev Tunnels 官方文件沒有說明是否支援 SSE 串流，而 esl-mcp 用 SSE 回應，所以這一步不能省略；接上 ChatGPT 後也要實際產生一次預覽圖。

**限制**（以 Microsoft 官方文件為準）：

- 每位使用者每月 5 GB 流量；每個 port 每分鐘 1,500 個請求；單一請求內容最大 16 MB。
- tunnel 預設 30 天沒有使用就會過期，過期後要重做步驟 3，網址也會改變。

**測試結束**：按 `Ctrl+C` 停止；不再使用時執行 `devtunnel delete <TUNNEL_ID>`。

### 6.3 預覽圖連結

ChatGPT 不一定會顯示工具直接回傳的圖片。設定對外網址後，`compose_template`、`render_preview` 等會回傳圖片的工具，會多附一個 `preview_url`，讓使用者點開看。

1. 確認 nginx 設定裡有 `location /preview/`（6.1 和 6.2 的範例都已包含）。**之前已經安裝過的主機**，用下面的指令補上，秘密路徑不會變；只要執行一次：

   ```bash
   sudo cp /etc/nginx/conf.d/esl-mcp.conf /root/esl-mcp.conf.bak
   grep -q 'location /preview/' /etc/nginx/conf.d/esl-mcp.conf || \
     sudo sed -i 's#^    location / { return 404; }#    location /preview/ {\n        proxy_pass http://127.0.0.1:8766/preview/;\n        proxy_set_header Host 127.0.0.1:8766;\n    }\n\n&#' /etc/nginx/conf.d/esl-mcp.conf
   sudo nginx -t && sudo systemctl reload nginx
   ```

2. 在 `/etc/esl-mcp/esl-mcp.env` 設定對外網址，**只到主機名稱，不要加秘密路徑**：

   ```bash
   ESL_PUBLIC_URL=https://mcp.example.com
   # 用 Dev Tunnels：ESL_PUBLIC_URL=https://<TUNNEL_ID>-8088.<區域>.devtunnels.ms（以 devtunnel host 顯示的網址為準）
   ```

3. 重新啟動：`sudo systemctl restart esl-mcp`

- 拿到連結的人在有效期間內都看得到那張圖，但不能用它操作 ESL。
- 圖片只存在記憶體，最多保留 100 張；過期或 esl-mcp 重新啟動後，連結就失效，重新產生預覽即可。
- 用 Dev Tunnels 時，第一次用瀏覽器開啟可能會先看到安全提醒頁，按繼續即可。`devtunnel host` 要保持執行；重建 tunnel 後網址會變，要更新 `ESL_PUBLIC_URL`。

## 7. 在 ChatGPT 新增

個人帳號：

1. 用瀏覽器開 `https://chatgpt.com/plugins`。
2. 按「＋」，選 **Add custom MCP server**。
3. 填名稱（例如 `ESL Template`）和說明。
4. **Connection** 填 `https://mcp.example.com/<SECRET>/mcp`；用 Dev Tunnels 則填 `https://<TUNNEL_ID>-8088.<區域>.devtunnels.ms/<SECRET>/mcp`。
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
- **預覽圖要自己看**：ChatGPT 不一定會顯示圖片，模型也可能看不到。請點 `preview_url` 連結確認畫面，再同意存檔。

esl-mcp 改版後：先依第 10 節「更新版本」更新主機，再到 ChatGPT 的 plugin 設定頁按重新整理，才會讀到新的工具和說明。

### 8.1 附一張圖，做成一樣的模板

在 ChatGPT 附上菜單、價格標或海報的圖片，然後輸入：

```
@ESL Template 請參考我附的圖片，做成一樣的模板。先列出你讀到的品名和價格讓我核對，再把會變動的文字做成商品資料，其他部分當底圖。給我 preview_url，我確認後再存檔。
```

| 步驟 | 工具 | 使用者要做的事 |
|---|---|---|
| 1. 接收附圖 | `load_attached_image` | 無 |
| 2. 讀出文字和價格 | （模型看圖） | **核對文字和價格** |
| 3. 建立商品資料 | `request_upload_items` → `confirm_action` | 同意上傳 |
| 4. 清掉會變動的文字做成底圖，把欄位疊回原位 | `recreate_from_image` | 開 `preview_url` 和原圖比對 |
| 5. 存到 ESL | `request_save_template` → `confirm_action` | 同意存檔 |

- 文字位置由模型看圖估計，可能要請它調整一兩次，例如「第三行價格往右一點」。
- 文字如果壓在照片或漸層上，清掉後會看到色塊，這種文字建議留在底圖。
- 底圖裡的內容不會跟著商品資料改變；原圖的 QR code 也留在底圖，存檔前請實際掃描確認。
- 沒有全彩的面板只能顯示幾種顏色，照片會比較粗糙。
- 字型用 ESL 已安裝的字型，不會和原圖完全相同。

## 9. 正式上線前必須完成

| 項目 | 原因 |
|---|---|
| **OAuth 登入** | 「不驗證」加秘密路徑只是權宜做法：網址外流就等於帳號外流。esl-mcp 需要加上 OAuth（接公司的 Entra ID、Keycloak 或 Auth0），ChatGPT 端改選 OAuth |
| **server 說明前 512 字** | OpenAI 建議前 512 字要能單獨看懂；需把「先檢查、存檔前要經使用者同意」移到最前面 |
| **使用者稽核** | 所有 ChatGPT 使用者共用一個 ESL 帳號；接上 OAuth 後，可在稽核記錄寫下是誰操作 |

## 10. 維運

```bash
sudo journalctl -u esl-mcp -f                       # 即時記錄
sudo journalctl -u esl-mcp | grep esl_mcp.audit     # 存檔、上傳、刪除的稽核記錄
sudo journalctl -u esl-mcp | grep esl_mcp.toolcall  # 每次工具呼叫的結果、錯誤和參數
sudo systemctl restart esl-mcp                      # 修改 /etc/esl-mcp/esl-mcp.env 後
```

- **更新版本**：拉下最新程式、重新安裝，再重新啟動：

  ```bash
  cd /home/advantech/workspace/esl-mcp
  git pull --ff-only
  .venv/bin/pip install .
  sudo systemctl restart esl-mcp
  ```

- **刪除備份**：如果開了 `ESL_DELETE=on`，刪除前的備份在 `/var/lib/esl-mcp/deleted/`。
- **停用**：`sudo systemctl disable --now esl-mcp`，並在 ChatGPT 移除這個 plugin；用 Dev Tunnels 時也要執行 `devtunnel delete <TUNNEL_ID>`。測試結束請務必停用，或換掉秘密路徑。

## 11. 常見問題

| 症狀 | 原因與處理 |
|---|---|
| ChatGPT 顯示連不上 | 網址少了結尾的 `/mcp`；或防火牆沒開 443；或憑證無效。用 Dev Tunnels 時，確認 `devtunnel host <TUNNEL_ID>` 還在執行 |
| certbot 顯示 `Cannot issue for "mcp.example.com"` | 沒有把範例網域換成自己的網域；沒有網域請改用第 6.2 節 |
| nginx 啟動失敗，顯示 `Address already in use` | 80 或 443 已被其他程式占用，用 `sudo ss -ltnp` 查看；可改用第 6.2 節 |
| Dev Tunnels 網址要求登入 | tunnel 沒有開放匿名：`devtunnel access create <TUNNEL_ID> --anonymous` |
| `421 Invalid Host header` | nginx 沒有 `proxy_set_header Host 127.0.0.1:8766;` |
| 回應卡住或很久才出來 | nginx 沒有 `proxy_buffering off;` |
| `502 Bad Gateway` | esl-mcp 沒在跑：`systemctl status esl-mcp`、`journalctl -u esl-mcp` |
| 工具回 ESL 登入錯誤 | 檢查 `ESL_BASE_URL`、帳號密碼；在主機上 `curl -u <帳號>:<密碼> <ESL_BASE_URL>/esl/v1/fonts` |
| 搜尋字型失敗 | 主機連不到 Google Fonts；改 `ESL_GOOGLE_FONTS=off` 或開放對外連線 |
| 讀不到圖片 | 檔案不在 `ESL_IMAGE_DIRS` 指定的資料夾內 |
| ChatGPT 要求把附圖放到主機 | 還在用舊的工具清單：到 plugin 設定頁按重新整理，開新對話，重新附圖 |
| `load_attached_image` 失敗 | 查看 `esl_mcp.toolcall` 記錄。`HTTP 403`／`404`：下載連結可能過期，重新附圖；`failed (ConnectTimeout)`：主機無法對外連線 |
| 工具沒有回傳 `preview_url` | 沒有設定 `ESL_PUBLIC_URL`，或設定後沒有重新啟動 esl-mcp |
| 預覽圖連結顯示 `404` | 連結過期或 esl-mcp 重新啟動過，重新產生預覽；新連結也是 404 時，檢查 nginx 有沒有 `location /preview/` |
| ChatGPT 沒出現新工具 | 到 plugin 設定頁按重新整理 |

參考：OpenAI〈Add custom MCP server〉https://developers.openai.com/api/docs/guides/developer-mode

參考：Microsoft〈Dev tunnels CLI〉https://learn.microsoft.com/en-us/azure/developer/dev-tunnels/cli-commands
