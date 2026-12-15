# Deploy — সব ডিভাইসে (PC / Android / iOS) ড্যাশবোর্ড দেখা

অ্যাপটা Flask + ব্যাকগ্রাউন্ড থ্রেড। একই URL-এ ফোন ও PC দুটোই ঢুকতে পারবে।
`/` ড্যাশবোর্ড, `/healthz` হেলথ চেক, `/api/status` JSON।

---

## ১. লোকাল Wi-Fi (আজই, সবচেয়ে দ্রুত)

```powershell
cd "C:\Users\MY PC\Desktop\trading all file\news"
python server.py
```

- PC: `http://127.0.0.1:5000`
- ফোন (একই Wi-Fi): `http://<PC-এর-LAN-IP>:5000`
  - IP জানতে: `ipconfig` → IPv4 Address (যেমন `172.20.10.2`)
- Windows Firewall-এ Python-কে private network access দিন।

সীমাবদ্ধতা: PC চালু না থাকলে বন্ধ; বাইরের নেটওয়ার্ক থেকে ঢোকা যাবে না।

---

## ২. Render (সবচেয়ে সহজ পাবলিক URL)

Repo-তে `Dockerfile` ও `render.yaml` আগেই আছে।

1. কোড GitHub-এ পুশ করুন।
2. Render → **New → Web Service** → repo সিলেক্ট → Runtime **Docker**।
   `render.yaml` থাকলে **New → Blueprint** দিয়ে সরাসরি deploy করা যায়।
3. Environment:
   - `DASHBOARD_ACCESS_KEY` = একটি লম্বা র‍্যান্ডম স্ট্রিং
     (না দিলে paper write endpoint বন্ধ থাকবে; পড়ার ড্যাশবোর্ড চলবে)।
   - `APP_DATA_DIR` = `/var/data`
4. `render.yaml`-এ ১ GB disk mounted আছে — paper state, calendar cache,
   `signal_log.jsonl` টিকে থাকবে।
5. Deploy শেষে `https://<name>.onrender.com` পাবেন।

**ফ্রি প্ল্যানের সীমা:** ১৫ মিনিট নিষ্ক্রিয় থাকলে sleep করে (প্রথম লোড ধীর),
আর free tier-এ persistent disk নেই — ledger/log রিসেট হতে পারে।
সারাক্ষণ চালাতে `starter` প্ল্যান বা VPS ব্যবহার করুন।

### ফোনে অ্যাপের মতো ইনস্টল

- **Android (Chrome):** menu → **Install app / Add to Home screen**
- **iOS (Safari):** Share → **Add to Home Screen**
- PWA manifest + service worker আগেই কনফিগার করা (`/static/manifest.webmanifest`)।
- ইনস্টল/অফলাইন ক্যাশ ঠিকমতো কাজ করতে **HTTPS** দরকার — Render স্বয়ংক্রিয় HTTPS দেয়।

---

## ৩. VPS + Docker (সবচেয়ে স্থিতিশীল)

```bash
git clone <your-repo> cockpit && cd cockpit
docker build -t cockpit .
docker run -d --name cockpit --restart unless-stopped \
  -p 80:10000 \
  -e DASHBOARD_ACCESS_KEY='change-me-long-random' \
  -e APP_DATA_DIR=/var/data \
  -v cockpit-data:/var/data \
  cockpit
```

- `Dockerfile` ইতিমধ্যে `gunicorn --workers 1 --threads 8` চালায়।
- HTTPS-এর জন্য সামনে Caddy/Nginx বসান (Caddy সবচেয়ে সহজ):
  ```
  cockpit.example.com {
      reverse_proxy 127.0.0.1:80
  }
  ```
- ডেটা `cockpit-data` volume-এ থাকে; redeploy-এ মুছবে না।

Railway/Fly.io-ও একই Dockerfile দিয়ে চলবে — শুধু **১টি instance** রাখুন।

---

## ৪. যেসব নিয়ম ভাঙা যাবে না

| বিষয় | কারণ |
|---|---|
| **একটির বেশি instance/replica নয়** | প্রতি instance-এ background sync thread চলে; ডুপ্লিকেট fetch ও log হবে। `--workers 1` রাখুন। |
| **`APP_DATA_DIR` writable + persistent** | calendar cache, paper ledger, signal log এখানে লেখে। |
| **`DASHBOARD_ACCESS_KEY` সেট করুন** | `/api/paper/*` write endpoint গুলো এর অভাবে বন্ধ থাকে। পাবলিক URL-এ অবশ্যই সেট করুন। |
| **আউটবাউন্ড ইন্টারনেট** | yfinance (Yahoo) + Forex Factory feed দরকার। কিছু cloud IP rate-limit করে — quote পুরনো হলে VPS/proxy দেখুন। |
| **একই event-এ একাধিক worker নয়** | ডুপ্লিকেট signal log প্রতিরোধ। |

---

## ৫. আপডেট ও ব্যাকআপ

```bash
git pull
# Render: autoDeploy চালু থাকলে নিজেই redeploy হবে
# VPS:
docker build -t cockpit . && docker restart cockpit
```

ব্যাকআপ (VPS):

```bash
docker cp cockpit:/var/data/paper_trading_state.json .
docker cp cockpit:/var/data/signal_log.jsonl .
```

---

## ৬. চেকলিস্ট (deploy-এর পর)

- [ ] `https://<url>/healthz` → `{"status":"ok"}`
- [ ] `/` → ড্যাশবোর্ড লোড হয়
- [ ] `/api/status` → `prices`, `news_playbook`, `spike_radar` আছে
- [ ] ফোনে Add to Home Screen কাজ করে
- [ ] `DASHBOARD_ACCESS_KEY` সেট, write endpoint 401/503 দেয়
- [ ] কয়েক মিনিট পর quote timestamp আপডেট হচ্ছে
