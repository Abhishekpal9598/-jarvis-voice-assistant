# Jarvis Voice Assistant

Jarvis Voice Assistant is a Python-based browser voice assistant that connects a local web interface (`static/index.html`) to Google Gemini Live over VideoSDK real-time audio rooms.

## Features

- **Real-time voice interaction:** Low-latency two-way voice sessions in your browser.
- **Microphone selection:** Choose your preferred audio input device from the browser dropdown after connecting.
- **Mute / unmute control:** Toggle your microphone on or off at any time during an active session.
- **Multilingual conversation:** Supports Hindi, Hinglish, and English conversation.
- **Audio responses:** Streams spoken responses back to the browser in real time.

## Architecture

```text
Browser microphone → VideoSDK → Python agent → Gemini Live → VideoSDK → Browser audio output
```

1. `web_voice_server.py` runs a local Starlette + Uvicorn server on `http://127.0.0.1:8000`, serves `static/index.html`, creates a VideoSDK room, starts the Python voice agent (`main.py`), and issues a room-scoped browser RTC token.
2. The browser connects to the VideoSDK room via the VideoSDK JavaScript SDK and streams microphone audio.
3. The Python agent bridges the VideoSDK audio stream to Google Gemini Live and sends Gemini's audio responses back through VideoSDK to the browser.

## Technology Stack

- **Backend:** Python, VideoSDK Agents (`videosdk-agents`), VideoSDK Google Plugin (`videosdk-plugins-google`), Starlette, Uvicorn, PyJWT, Requests, python-dotenv
- **AI:** Google Gemini Live (`google-genai`)
- **Browser Interface:** `static/index.html` (HTML/CSS/JavaScript + VideoSDK JS SDK)
- **Dependencies:** Pinned in `requirements.txt`

## Project Structure

- `web_voice_server.py` — Local Starlette/Uvicorn server and session API (`http://127.0.0.1:8000`)
- `main.py` — Voice agent session configuration (`MyVoiceAgent` and `start_session`)
- `static/index.html` — Browser voice interface
- `requirements.txt` — Python dependencies
- `.env.example` — Template for required environment variables

## Windows Setup

### Prerequisites

- Windows 10 or Windows 11
- Python 3.10+ installed and available on `PATH`
- A working microphone and speakers/headphones
- Active API credentials for Google Gemini and VideoSDK (check each provider's pricing and quota limits)

### 1. Open the Project Folder

In PowerShell or Command Prompt:

```powershell
cd C:\Projects\jarvis-voice-assistant
```

### 2. Create and Activate a Python Virtual Environment

Create the virtual environment:

```powershell
python -m venv .venv
```

Activate it in **PowerShell**:

```powershell
.\.venv\Scripts\Activate.ps1
```

Or activate it in **Command Prompt (`cmd.exe`)**:

```cmd
.\.venv\Scripts\activate.bat
```

> If PowerShell blocks script execution, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` and activate the virtual environment again.

### 3. Install Dependencies

```powershell
pip install -r requirements.txt
```

### 4. Configure Environment Variables

Copy `.env.example` to `.env`:

```powershell
Copy-Item .env.example .env
```

Open `.env` and fill in your credentials:

```env
GOOGLE_API_KEY=your_google_api_key
VIDEOSDK_API_KEY=your_videosdk_api_key
VIDEOSDK_SECRET_KEY=your_videosdk_secret_key
```

> Keep `.env` private and never commit real API keys or secrets to version control.

## Running the Assistant

### 1. Start the Local Server

With your virtual environment activated, run:

```powershell
python web_voice_server.py
```

The server listens on `http://127.0.0.1:8000`.

### 2. Open the Browser Interface

1. Open a modern browser (such as Chrome or Edge) and navigate to:
   ```text
   http://127.0.0.1:8000
   ```
2. Click **Connect** and grant microphone permission when prompted.
3. Optionally choose a different input device from the **Microphone** dropdown.
4. Speak in English, Hindi, or Hinglish and listen for the audio response.
5. Use **Mute Mic** / **Unmute Mic** to control your microphone, and click **Disconnect** when finished.

## Troubleshooting

### Microphone Permission Issues

- **Browser blocked microphone access:** Click the site permissions/lock icon in your browser's address bar, allow **Microphone**, and reload `http://127.0.0.1:8000`.
- **Wrong input device selected:** Check the **Microphone** dropdown in the UI and make sure your active headset or microphone is selected.
- **Windows privacy settings:** Open **Settings → Privacy & security → Microphone** and verify that microphone access is enabled for desktop apps and your browser.
- **Insecure origin error:** Always open `http://127.0.0.1:8000` (or `http://localhost:8000`). Accessing over a non-local plain HTTP address prevents browser microphone capture.

### API Key Errors

- **Missing or empty credentials:** Ensure `.env` exists in `C:\Projects\jarvis-voice-assistant` and defines non-empty values for `GOOGLE_API_KEY`, `VIDEOSDK_API_KEY`, and `VIDEOSDK_SECRET_KEY`.
- **Token or room creation failure:** Verify that `VIDEOSDK_API_KEY` and `VIDEOSDK_SECRET_KEY` belong to the same VideoSDK account and have not expired or been revoked.
- **Gemini Live errors or no AI reply:** Verify that `GOOGLE_API_KEY` is valid and has access and available quota for Gemini Live.

### Connection Problems

- **Page does not load:** Confirm `python web_voice_server.py` is still running in your terminal without errors and that port `8000` is not occupied by another application.
- **403 Forbidden from `/api/session`:** `web_voice_server.py` restricts requests to local loopback hosts (`127.0.0.1` and `localhost`). Open `http://127.0.0.1:8000` directly in your browser.
- **Timed out waiting for agent / WebRTC failures:** Check your internet connection, firewall, or VPN settings—outbound HTTPS, WebSocket, and WebRTC traffic to VideoSDK and Google Gemini Live must be allowed.
- **Stale session state:** Click **Disconnect**, wait a few seconds, and click **Connect** again, or restart `python web_voice_server.py`.
