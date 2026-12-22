# ESL MCP Server（第一階段：讀取、檢查、預覽）

讓 AI Agent 透過 MCP 設計 ESL（電子紙標籤）template：讀取面板型號、字型、商品資料與現有 template，依照 ESL server 實際的繪製規則檢查 template，並產生預覽圖讓模型自己看、自己修。

```
AI Agent ──MCP──▶ esl-mcp ──REST /esl/v1──▶ ESL Server
                     │
                     └─ 本機繪製草稿（使用 server 的字型檔、相同的排版規則）
```

不需要修改 ESL 後端，只使用既有的 API。**第一階段完全唯讀**：不會建立、修改或刪除任何 template（存檔放在第三階段，屆時會加上人工確認）。

## 工具

| 工具 | 用途 | 呼叫的 ESL API |
|---|---|---|
| `list_panel_types` | 面板型號：解析度、直式／橫式畫布大小、可用顏色、預設與最小可讀字級 | `GET /esl/v1/settings`（`Custom.Config.panelType`，與 template 編輯器相同來源） |
| `list_fonts` | server 上的字型，以及 `fontfamily` 的正確寫法 | `GET /esl/v1/fonts` |
| `list_item_groups` | 商品群組與欄位：型別、範例、最長長度（用來決定文字框大小） | `GET /esl/v1/items`（分頁讀取；沒有專門的群組 API） |
| `get_items` | 某群組的範例商品資料與 item code | `GET /esl/v1/items/name/{group}` |
| `list_templates` | 已存的 template，可依面板、群組、名稱篩選 | `GET /esl/v1/templates/simple` |
| `get_template` | 讀一份 template 的 JSON；內嵌圖片換成 `blob:` 代號以節省 token | `GET /esl/v1/templates/{tid}` |
| `validate_template` | 依 server 實際行為檢查草稿或已存的 template（見下方） | 上面幾個 API + 字型檔 `GET /esl/v1/fonts/file/{fid}` |
| `render_preview` | 預覽圖：已存的 template 用 **server 的預覽**（精確）；草稿在**本機繪製**（接近，非逐像素一致），並換成面板可顯示的顏色 | `GET /esl/v1/templates/preview/{name}/{group}`、`/preview/image/{name}/{code}`、`GET /esl/v1/images/{group}/{file}` |

建議流程（也寫在 server 的 instructions 裡）：選面板 → 看欄位與真實資料 → 參考現有 template → 寫 JSON → `validate_template` 修到沒有 error/warning → `render_preview` 看圖修正，重複直到滿意。

## `validate_template` 檢查什麼

用 template 所屬群組最多 30 筆真實商品資料、server 自己的字型檔來量測，回報最差的情況（例如最長的料號）。

| 類別 | 檢查項目 |
|---|---|
| server 會畫不出來（error） | 面板型號不存在、方向錯、template 寬高不是面板原生尺寸、元素類型不支援、位置不是 `"12px"` 字串、`lineWidth`／`show` 等不是字串、綁定的欄位不存在、字型未安裝、條碼類型不支援、文字與背景同色 |
| 看得出來的瑕疵（warning） | 面板無法顯示的顏色（並說明會變成哪個顏色）、文字超出框、元素重疊或被蓋住、超出畫布、字太小、對比不足、條碼比框寬或被畫布切掉、條碼太矮、QR code 太小或每個 module 不到 2px、條碼值無法編碼、show 條件寫錯 |
| 版面建議（info） | 左邊緣差 1–3px（差一點對齊）、長文字會換行、粗體沒有效果、QR 框不是正方形 |

## 從 server 原始碼確認的行為

這些行為影響設計，修改相關程式前請先讀（來源：`ESL-Server/ESLLib/.../esl/image/ImageItem.java`、`ImageTemplate.java`；並用測試機的預覽圖比對過）：

- **文字排版**：放得下就單行、垂直置中（`baseline = top + (height + fontHeight/2)/2`）；放不下就從框頂端開始換行，**不會裁切**，超出的行會畫到框外蓋住別的元素。
- **字型**：`fontfamily` 要寫成 2 或 3 個名稱（`"英文", "中文", "其他"`），每個字元依字元類別選字型；其他寫法 server 一律用 Noto Sans TC。
- **粗體沒有效果**：server 只有 regular 字型檔，`fontweight: bold` 畫出來和一般字相同（已用預覽圖確認）。強調請用字級、色塊或強調色。
- **條碼不會拉伸**：zxing 以 1px／module 編碼，從 `left+5` 開始畫，高度是框高減 10。值太長會超出框，甚至被畫布切掉。
- **QR code**：錯誤更正等級 L、沒有留白，以整數倍放大後置中。
- **圖片會被拉伸**成框的大小，不維持比例（本機預覽會在 `render_notes` 提醒）。
- **show 條件的數字比較**：`[欄位] == 值`／`!=` 在 server 是比較 Java 物件是否為同一個；只有 -128～127 的整數能正確比較，其他數字 `==` 永遠不成立、`!=` 永遠成立。請改用 `<`／`>`／`<=`／`>=`。
- **欄位不存在**：`eslText`／條碼／圖片綁定的欄位不存在時，整張 template 都會繪製失敗。
- **直式 template**：JSON 的寬高仍是面板原生尺寸；server 會把畫面旋轉後畫在橫式面板上，`render_preview` 會轉正再回傳。
- 字型檔下載、預覽圖必須送 `Accept: */*`，只送 `application/json` 會得到 406。

## 安裝

需要 Python 3.10 以上。

```powershell
cd E:\workspace\esl-mcp
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
```

## 設定

| 環境變數 | 說明 |
|---|---|
| `ESL_BASE_URL` | ESL server 根網址（不含 `/esl`），例如 `http://esl.example.com` |
| `ESL_USERNAME`、`ESL_PASSWORD` | ESL 帳號（以 HTTP Basic 送出） |
| `ESL_TOKEN` | 或改用 JWT（以 Bearer 送出，優先） |
| `ESL_VERIFY_TLS` | 預設 `true` |
| `ESL_TIMEOUT_SEC` | 預設 `30` |
| `ESL_CACHE_DIR` | 字型檔快取，預設 `%LOCALAPPDATA%\esl-mcp`（內建中文字型約 40 MB，第一次量測時下載） |

server 不會讀 `.env` 檔，請設成真的環境變數或寫在 MCP client 設定裡。建議另外開一個**唯讀權限的帳號**給 AI 使用，不要用 root。

## 部署到 Claude Code

```powershell
claude mcp add esl --scope user `
  -e ESL_BASE_URL=http://4.145.112.45/ `
  -e ESL_USERNAME=root `
  -e ESL_PASSWORD=P@ssw0rd `
  -- E:\workspace\esl-mcp\.venv\Scripts\python.exe -m esl_mcp
```

其他 MCP client 用 stdio 啟動 `python -m esl_mcp`；或用 `--transport streamable-http --port 8766` 啟動 HTTP 服務。

## 測試

```powershell
.venv\Scripts\python -m pytest -q
```

測試用內建的假 ESL server（`tests/fake_esl.py`），不需連線。文字量測的測試需要一個系統 TrueType 字型（Windows 的 Arial 或 Linux 的 DejaVu Sans，可用 `ESL_TEST_FONT` 指定），找不到時會略過。

## 限制

- 本機預覽是近似結果：字型 hinting（Java2D 與 FreeType）不同，條碼條紋圖樣與 server 不完全相同（但寬度一致），不做 dithering。最終請以存檔後的 server 預覽為準。
- 直式 template 的 server 預覽旋轉，是依原始碼推導；測試機上沒有直式 template，尚未用實機確認。
- `eslCars`（輪播）只畫外框，`eslGroup` 不會被 server 繪製（只是編輯器的群組框）。

## 下一步

- **第二階段**：`compose_template`。模型描述版面結構（列、欄、角色如 title／price／body），由 server 換算成像素座標，並依面板尺寸套用字級與間距；加上 MCP prompt 形式的電子紙設計指南。
- **第三階段**：`request_save_template` → `confirm_action`（人工確認後才 `POST`／`PUT /esl/v1/templates`），預設只新增、不覆蓋；另外建立評估題庫。
