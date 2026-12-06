[README.md](https://github.com/user-attachments/files/35942162/README.md)
# 🎵 Spotify & Apple Music Playlist Downloader

A Python playlist-to-MP3 downloader that reads playlists from Spotify or Apple Music, searches for matching tracks online, and organizes the results into folders by playlist. It is designed to reduce the repetitive work of finding and organizing tracks one at a time when you want a personal music library for uses you are authorized to make.

> This is an independent community project. It is not affiliated with Spotify, Apple, YouTube, SoundCloud, or yout.com.

## The everyday problem it solves

Streaming playlists are easy to build, but it can be tedious to make a separate, organized collection of tracks for a device, personal archive, or other permitted use. This script automates the repetitive steps: it reads playlist track details, searches for likely matches, downloads available audio, and sorts the MP3 files into playlist folders.

The script reads playlist metadata from the service you choose. It searches separately for matching audio on YouTube and SoundCloud; it does **not** export Spotify or Apple Music offline files or remove DRM. Track availability, match accuracy, and audio quality depend on the sources found.

## Features

- **Two playlist services:** choose Spotify or Apple Music in the local configuration file.
- **Browser-based access:** opens Edge or Chrome so you can sign in and complete any verification prompts.
- **Track matching:** searches using song and artist information and checks candidate details such as title and duration.
- **Multiple download modes:** use yout.com, yt-dlp, or automatic fallback.
- **Organized output:** saves MP3s in a folder for each playlist.
- **Duplicate handling:** skips tracks already saved and can reuse a track that appears in more than one playlist.
- **Resume-friendly runs:** stop and rerun the script; existing downloads are checked so the run can continue.
- **Review and retry tools:** inspect uncertain matches, choose a candidate, or search for uncertain tracks again.
- **Run reports:** writes a colored HTML summary and CSV/log files to help review results and troubleshoot failures.
- **Flexible filtering:** test a few tracks or process playlists whose names match a chosen phrase.

## How it works

1. Select **Spotify** or **Apple Music** in `account_credentials.txt`.
2. The script opens the selected browser and reads playlists available in the signed-in account's library.
3. For each track, it searches for candidates by title and artist, then checks the available track details.
4. The selected download mode gets the audio and saves it as an MP3 under the matching playlist folder.
5. The script records downloaded, skipped, uncertain, or failed items in its summary and logs.

The script processes playlists from the account signed in for that run. To use another account, sign into that account in the opened browser and select the correct service in the local configuration.

## Download modes

Set `downloader` in `account_credentials.txt` to one of these values:

| Mode | What it does | Notes |
| --- | --- | --- |
| `yout` | Uses yout.com in the browser to convert a YouTube result to MP3. | The service may apply limits or show a verification prompt. |
| `yt-dlp` | Uses yt-dlp to search and download from YouTube, with SoundCloud as another candidate source. | Requires FFmpeg for audio conversion to MP3. |
| `auto` | Tries yout.com first, then falls back to yt-dlp sources when needed. | Install FFmpeg to enable the yt-dlp fallback. |

Search results are best-effort. A matching title does not guarantee the exact recording, version, or quality you intended, so review uncertain matches before retrying them.

## Requirements

- Windows 10 or later is the documented setup.
- Python 3.10 or newer.
- Microsoft Edge or Google Chrome.
- Internet access and an account with access to the playlists you want to read.
- FFmpeg when using `yt-dlp` or enabling the yt-dlp fallback in `auto` mode.

The Python packages are listed in `requirements.txt`: Playwright, yt-dlp, and Mutagen.

## Installation

Clone the repository and install the Python packages:

```powershell
git clone https://github.com/Anirudhdhuhan/Python-Script-to-download-songs-offline.git
cd Python-Script-to-download-songs-offline
python -m pip install -r requirements.txt
```

Install FFmpeg on Windows if you plan to use `yt-dlp` or `auto` mode:

```powershell
winget install Gyan.FFmpeg
```

If the script cannot use the installed Edge or Chrome browser, install Playwright's Chromium browser as a fallback:

```powershell
python -m playwright install chromium
```

## Configure your account locally

Create `account_credentials.txt` in the project folder. This file is intentionally excluded from Git by `.gitignore`; **keep it private and never commit it**.

```ini
app = Spotify
email = your-account-email
password = your-account-password
downloader = auto
browser = edge
duration_tolerance = 5
output_folder = song
```

Replace the example email and password with the account you intend to use. Set `app` to `Apple Music` to read Apple Music playlists. Choose `edge` or `chrome` for `browser`; choose `yout`, `yt-dlp`, or `auto` for `downloader`.

The first run opens a browser window. Sign in there and complete any captcha, two-factor authentication, or other verification prompt. Keep the browser window open until the run finishes. The browser profile stores the session locally to make later runs easier; do not share or upload that profile.

## Run the downloader

Process all playlists visible in the selected account's library:

```powershell
python playlist_downloader.py
```

Useful options:

```powershell
# Try only the first 2 tracks in playlists whose name contains "Workout"
python playlist_downloader.py --limit 2 --playlist "Workout"

# Try the first 5 tracks in every playlist
python playlist_downloader.py --limit 5

# Use 2 concurrent workers (allowed: 1 through 6; default: 1)
python playlist_downloader.py --workers 2

# Search again for tracks previously marked uncertain
python playlist_downloader.py --again

# Download the candidate numbers you selected in logs/unmatched_songs.csv
python playlist_downloader.py --retry
```

`--playlist` matches playlist names containing the supplied text. `--limit` restricts the number of tracks read from each matching playlist, which is useful for a small first run.

## Output and reports

By default, downloaded songs are saved like this:

```text
song/
└── Playlist Name/
    └── Song Title - Artist.mp3
```

Change `output_folder` in `account_credentials.txt` to choose another output directory. The script creates playlist folders when it has tracks to save.

Run information is written under `logs/`, including:

- `summary.html` — a colored report for the latest run.
- `run_log.txt` — a readable record of the run.
- `unmatched_songs.csv` — uncertain tracks and candidate choices.
- `failed_downloads.csv` — tracks the script could not download.
- `layout_problems/` — diagnostic screenshots when a supported website's layout changes.

To retry uncertain tracks, open `logs/unmatched_songs.csv`, enter `1`, `2`, or `3` in the **Your choice** column for each track you want, save the file, then run `python playlist_downloader.py --retry`. Use `--again` to search for uncertain tracks again without choosing a candidate first.

## Troubleshooting

- **The browser asks for a captcha or code:** complete the prompt in the browser window and leave the script running.
- **No playlists are found:** check the `app` setting, confirm the correct account is signed in, and make sure the playlists appear in that account's library.
- **Too many uncertain matches:** increase `duration_tolerance` to `10` or `15`, then use `--again`. A larger tolerance may also allow less accurate matches, so review the candidates.
- **yout.com is limited or stuck:** try fewer workers or switch to `auto` / `yt-dlp` mode.
- **FFmpeg is missing:** install it, reopen PowerShell, and check `ffmpeg -version`.
- **The summary reports a website layout change:** the affected website may have changed its design. Check `logs/run_log.txt` and `logs/layout_problems/`; the script may need an update.

For detailed Windows setup instructions, see [`HOW_TO_RUN.txt`](HOW_TO_RUN.txt).

## Privacy, rights, and limitations

- `account_credentials.txt`, `song/`, `logs/`, the Edge browser profile, and Python cache folders are excluded by `.gitignore`. Do not upload credentials, browser session data, or copyrighted audio to the repository.
- The script is a best-effort matcher, not a guarantee that every playlist track will be found or that every result is the exact recording you expect. Online sources, site layouts, regional availability, and rate limits can change.
- Only download or keep audio when you have the rights or permission to do so. Follow the terms of the music services and source websites, and your local laws.

## GitHub topics

Suggested repository topics: `python`, `spotify`, `apple-music`, `playlist-downloader`, `yt-dlp`, `mp3`, `music-library`, `playwright`, `soundcloud`.

## License

No license file is currently included in this repository. Until a license is added, reuse and redistribution are not explicitly licensed.
