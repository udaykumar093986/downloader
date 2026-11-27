# OmniDownloader - Universal Online Video & Audio Downloader

A modern, fast, and responsive web application to download videos and audio from virtually any online source (YouTube, Instagram, TikTok, X / Twitter, Facebook, Reddit, Vimeo, Twitch, and 1,000+ others) with full resolution control (up to 4K) and MP3 audio extraction.

Powered by **FastAPI**, **yt-dlp**, and **FFmpeg**.

---

## Features

- **Universal Platform Support**: Works with YouTube, Instagram Reels/Posts, TikTok, X (Twitter), Facebook, Reddit, Vimeo, Twitch clips, and direct media URLs.
- **Quality & Format Selection**:
  - **Video**: 4K (2160p), 1440p, 1080p Full HD, 720p HD, 480p, 360p, or Best Available (MP4).
  - **Audio**: MP3 (320kbps High Quality, 192kbps Standard, 128kbps Compact) or original M4A/AAC.
- **Rich Media Preview**: Instant metadata extraction showing video title, thumbnail, creator, duration, and platform badge.
- **Real-Time Progress Tracking**: Live progress bar with download percentage, download speed (MB/s), estimated time remaining (ETA), and FFmpeg conversion status via Server-Sent Events (SSE).
- **Download Management & History**: View all completed downloads, download directly through browser, open the local downloads folder with one click, or delete downloaded files.
- **File Converter**: Upload an audio or video file and convert it with FFmpeg - MP4 to MP3, WAV to MP3, MKV to MP4, video to GIF and more. Audio: MP3, M4A, WAV, FLAC, OGG, OPUS (with bitrate choice). Video: MP4, WEBM, MKV, MOV, AVI, GIF (with resolution choice). Compatible videos are repackaged instantly without re-encoding. Upload limit defaults to 300 MB (`CONVERT_MAX_MB` env var).
- **One-Click Startup**: Double-click `start.bat` to launch and open in browser.

---

## Quick Start

### 1. Requirements
- Python 3.10+ (Python 3.14+ installed)
- FFmpeg (installed and added to PATH)

### 2. Launch the App
Simply double-click:
```bat
start.bat
```
Or run from terminal:
```powershell
.\.venv\Scripts\python.exe run.py
```

The web interface will automatically open in your browser at:
**http://localhost:8000**

### 3. Use on Mobile Phone (Same Wi-Fi)
1. Ensure your phone and your PC are connected to the same Wi-Fi network.
2. In the PC web interface, click **"Use on Phone"** in the top navigation bar to display the QR code.
3. Scan the QR code with your phone camera or visit:
   **http://<YOUR-PC-IP>:8000** (e.g. `http://192.168.0.3:8000`)
4. Any video downloaded on your phone saves directly to your phone's storage.

---

---

### Fix YouTube "Sign in to confirm you're not a bot" on Render

YouTube shows this check to cloud-server IPs (like Render's), so some YouTube links fail on the hosted site even though they work on your PC. Giving the server cookies from a signed-in YouTube account avoids most of these checks.

> Use a **spare Google account**, not your main one. YouTube may flag accounts used this way, and anyone with the cookies file can act as that account.

1. Open a **private/incognito** browser window and sign in to YouTube with the spare account.
2. In the same tab, go to `https://www.youtube.com/robots.txt`.
3. Export the `youtube.com` cookies in **Netscape cookies.txt** format with an extension such as *Get cookies.txt LOCALLY* (Chrome) or *cookies.txt* (Firefox).
4. Close the private window right away (so YouTube doesn't rotate the exported cookies).
5. In the Render dashboard open your service, then **Environment → Secret Files → Add Secret File**:
   - Filename: `youtube_cookies.txt`
   - Contents: paste the whole exported file
6. Save. Render redeploys automatically.
7. Check `https://<your-app>.onrender.com/api/health`: it should show `"youtube_cookies": true`.

Cookies expire after a few weeks or months. When YouTube errors come back (the app then says the cookies have probably expired), repeat the steps and replace the secret file.

Other ways to supply cookies: set `YTDLP_COOKIES_FILE` to a cookies.txt path, put `youtube_cookies.txt` in the project folder when running locally, or paste the file's text into a `YTDLP_COOKIES` environment variable. Cookie files are git-ignored.

---

## Deploy to Cloud for 24/7 Access (Any Device, Anywhere)

Because this app uses Python and FFmpeg on the backend, it cannot run on static-only hosting like GitHub Pages. Instead, you can host your repository on GitHub and deploy it for free using:

### Option A: Render (Recommended - Free)
1. Push your repository to GitHub (see instructions below).
2. Go to [render.com](https://render.com) and sign in with GitHub.
3. Click **New +** -> **Web Service**.
4. Select your `downloader` repository.
5. Render will detect the `Dockerfile` automatically:
   - Environment: **Docker**
   - Plan: **Free**
6. Click **Create Web Service**. You will get a live public URL (e.g. `https://omnidownloader.onrender.com`) that works on any phone, tablet, or PC worldwide!

### Option B: Railway or Koyeb
- Works seamlessly by selecting **Deploy from GitHub repo** using the included `Dockerfile`.

---

## Pushing to GitHub

Run these commands in PowerShell or Command Prompt:

```powershell
# 1. Add your GitHub remote repository (replace with your repo URL)
git remote add origin https://github.com/udaykumar093986/downloader.git

# 2. Push to GitHub
git branch -M main
git push -u origin main
```


```
downloader/
├── app/
│   ├── main.py          # FastAPI web server, REST API, SSE stream
│   ├── downloader.py    # yt-dlp extraction & download engine
│   ├── models.py        # Pydantic schemas
│   ├── converter.py     # FFmpeg file converter (upload, probe, convert)
│   └── static/          # Web UI assets
│       ├── index.html   # Main dashboard
│       ├── app.js       # Dynamic frontend logic & SSE stream client
│       ├── converter.js # File converter UI
│       └── style.css    # Custom styles & glassmorphic accents
├── downloads/           # Saved media files directory
├── requirements.txt     # Python dependencies
├── run.py               # Application launcher
├── start.bat            # Windows quick-launch script
└── README.md            # Documentation
```

---

## API Endpoints

- `POST /api/info` - Inspect a video URL and return available formats and metadata
- `POST /api/download` - Trigger a background download task
- `GET /api/progress/{task_id}/events` - Real-time SSE stream for download progress
- `GET /api/files/{filename}` - Download the completed file
- `GET /api/history` - List all downloaded files
- `DELETE /api/history/{filename}` - Delete a file from disk
- `POST /api/open-folder` - Open the downloads directory in Windows File Explorer
- `GET /api/convert/formats` - List converter output formats and the upload limit
- `POST /api/convert/upload?filename=...` - Upload a file (raw body) and get its duration/streams
- `POST /api/convert` - Start a conversion; progress uses `/api/progress/{task_id}/events`
