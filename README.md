# Follower Analyzer 4.2

A local web application written in Python (zero external dependencies) designed to help you audit your Instagram social circle using your official Instagram data exports.

## ✨ Features

- **Privacy First:** Runs 100% locally on `127.0.0.1` using Python's built-in `http.server` — no Instagram login required.
- **ZIP & JSON Support:** Upload your official Instagram export `.zip` directly or select `following.json` and `followers_1.json` (plus additional follower JSON files).
- **Snapshot History & Comparison:** Automatically saves snapshots to `snapshots/` so you can compare two exports over time to see new followers, unfollows, username renames, deactivated/blocked accounts, and reactivations.
- **Smart Filtering:** Includes `famous_accounts.txt` (600+ celebrity/brand accounts) plus customizable `ignore_list.txt` and `deactivated_accounts.txt` filters.
- **Account Notes & Export:** Add personal notes to accounts (`account_notes.json`) and export filtered results to standalone HTML reports.
- **App-Mode Window:** Automatically launches in a clean standalone browser window (Edge/Chrome app mode when available, or your default browser).

## 🚀 How to Use

### 1. Get Your Data from Instagram

Since this app works offline, you need to request your data from Instagram:

1. Go to **Your Activity > Download your information**.
2. Select **Download or transfer information**.
3. Choose **Some of your information**.
4. Select **Followers and Following**.
5. Make sure to select **All time** for the time range (otherwise not all followers will be included).
6. **Crucial:** Change the **Format** to **JSON** (HTML will not work).
7. Once the file arrives, download it (you can upload the `.zip` directly or unzip it).

### 2. Run the Program

1. Ensure you have **Python 3.8+** installed.
2. Run the script:
   ```bash
   python "FAN 4.2.py"
   ```
3. The app will open automatically in a local window (`http://127.0.0.1:8765`).
4. Upload your Instagram `.zip` export or JSON files and click **Analyze**.

## 🛠️ Technical Details

- **Language:** Python 3.8+
- **Dependencies:** Standard library only (`http.server`, `json`, `zipfile`, `difflib`, `webbrowser`, `threading`, etc.) — no `pip install` needed.
- **Data Format:** Parses Instagram's `string_list_data` and `href` structures found in official account exports.

## Known Limitations

You might see accounts show up as not following you back whose profiles are unavailable on Instagram. Deleted accounts and accounts blocking you aren't always removed from Instagram's `following` and `followers` export lists.

## ⚖️ Disclaimer

This tool is not affiliated with, authorized, maintained, sponsored, or endorsed by Instagram or any of its affiliates or subsidiaries. This is an independent and unofficial tool for personal data analysis.
