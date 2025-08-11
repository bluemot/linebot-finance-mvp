# LINE Bot Finance MVP

- 薪水入帳：設定每月入帳日與金額（可選僅提醒）；到期自動入帳或提醒。
- 記支出：自然語句記帳，自動扣除餘額。
- 查餘額：同時回傳近30天支出合計與筆數。
- 分期：可選擇自動記帳扣款。
- 擴充功能（給 LLM）：以 RestrictedPython 執行 run(api, user_id, params)。

啟動：
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # 填你的 LINE 憑證
uvicorn main:app --reload --port 8000
# 後台 webhook 指向 /callback（開發可用 ngrok/Cloudflared）
