# ETF 資金流向監測

自動監測 ETF 每日資金流入流出的靜態頁面，涵蓋三個面向：

- **BTC / ETH 現貨 ETF**：來源 [Farside Investors](https://farside.co.uk)，每日各 ETF 明細＋完整歷史
- **各國股市 ETF**（美日中台韓印度等 30 國代表性 ETF）：iShares／State Street 官方公開的每日流通股數與淨值，以「股數變化 × 淨值」自行計算 1週/1月/3月/YTD/1年 淨流量與資產規模（歷史由發行商資料直接回補，非自行累積）
- **區域每日流量**（美國/日本/中國/歐洲/新興市場/拉美/全球）：各區域代表 ETF 加總（例：新興＝IEMG＋EEM）
- **市場熱力圖** `heatmap.html`：幣圈／美股／台股／全球指數／新聞熱度，資料由大阪主機 `feed/feed.py` 每 5 分鐘推到 `feed` 分支
- **風險警示**：前端即時計算的規則式預警——連續流出、單日流量異常值（z-score）、7日/30日動能背離、流出佔 AUM 比例（含絕對金額門檻）、整體風險偏好（risk-on/off 綜合判讀）、地緣政治叢集（台海、China+1、俄烏/歐洲能源、中東、美元避險）同步性判讀。非投資建議。

單位一律 US$m。**自動更新**：GitHub Actions 每日 4 次（UTC 01:30 / 07:30 / 13:30 / 19:30）抓資料寫入 `data/*.json`；頁面每 30 分鐘自動重新讀取。**零依賴**：純 HTML + SVG，可直接部署到 GitHub Pages。

## 結構

| 檔案 | 說明 |
|---|---|
| `index.html` | 監測頁面（BTC/ETH/全球股市 分頁） |
| `scripts/scrape.py` | Farside 完整歷史表格 → `data/btc.json`、`data/eth.json` |
| `scripts/scrape_issuers.py` | iShares 每檔 Data Download（Historical 工作表：成立以來每日 NAV＋股數）＋screener 當日值＋SSGA NAV 歷史 → `data/etf_history.json`（近 400 天）→ `data/stocks.json` |
| `scripts/scrape_stocks.py` | （已停用）舊 Trackinsight 抓取，該站封鎖程式存取 |
| `feed/feed.py` | 熱力圖資料收集（大阪主機 cron），不在 Actions 跑 |
| `scripts/receiver.py` | （工具）本機手動補資料用的接收器，部署不需要 |
| `.github/workflows/update-data.yml` | 定時自動更新 |

## 資料更新現況

- **加密 ETF（Farside）**：GitHub Actions 全自動，已驗證可用。
- **股市 ETF**：2026-11-30 起改 `scrape_issuers.py`，全自動。舊來源 Trackinsight 對所有非瀏覽器請求回 202（人機驗證），
  舊流程靠 session 內手動排程，過期後**停更 4 個月沒人發現**（2026-07-21 → 11-30）。教訓：workflow 股市步驟**不再**
  `continue-on-error`，失敗會讓 run 變紅並寄 GitHub 通知；email 日報在資料超過 3 天沒更新時顯示紅框警告。
- 不納入：Global X（GREK/ARGT，回 429）、VanEck（VNM）；挪威改用 iShares ENOR；Trackinsight 自選清單停用。
- iShares 舊的 `products/<id>/....ajax?fileType=xls` 下載連結 2026-11 已失效（只回產品頁 HTML），
  改用產品頁 Data Download 按鈕實際指向的 `blackrock.com/varnish-api/.../get-fund-document?portfolioId=…&component=fundDownload`。
  連續下載偶爾回空的 Historical 工作表，腳本有重試；整包只在歷史不足/有缺口/每 7 天下載一次，平常只打 screener。

## 本地執行

```
python scripts/scrape.py     # 更新資料
python -m http.server 8765   # 開 http://localhost:8765
```
