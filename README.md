# SME Finder

**Search résumés by skill, review candidate profiles and export a complete roster to Excel.**

SME Finder runs on Windows and opens in your browser. Local mode stores records in SQLite and works without a Gemini key.

**Test version** · 0.1.0-rc6 plus fixes from December 2026

[Run the Demo](#run-the-demo) · [Watch the Video](#watch-the-video) · [Walkthrough](#walkthrough) · [Project Layout](#project-layout) · [Contact](#contact)

![The People Database shows Casey Harper and Jordan Vale after a Docker search](docs/screenshots/search.png)

## Run the Demo

**Who lists both Python and Docker?** Try the actual app with the [three fictional résumés](examples). This demo uses a temporary workspace, separate from an installed copy. Close the server to discard the demo database.

1. Download the [source ZIP](https://github.com/Chris-Torres-dev/SME-Finder/archive/refs/heads/main.zip) and extract it.
2. Install [Python 3.13](https://www.python.org/downloads/) for Windows. Open PowerShell in the extracted folder containing this README.
3. Run the following commands. The first installation needs internet access.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r desktop\requirements.txt
.\.venv\Scripts\python.exe demo\run.py
```

Open [the local app](http://127.0.0.1:8516) and select **Create local workspace**. Keep PowerShell open while you work. Press **Ctrl+C** to stop the server.

## Watch the Video

**[Download the 1080p screen recording](demo/SME-Finder.webm?raw=true)** · 1 min 7 sec · [Chapter List](demo/chapters.md)

The video has on-screen instructions and no sound. It was recorded before the December 2026 fixes.

| Time | Chapter |
| --- | --- |
| 00:00 | Download SME Finder for Windows |
| 00:14 | Create a Local Workspace and Import Résumés |
| 00:37 | Search by Skill and Review a Profile |
| 00:52 | Export Candidates to Excel |

The opening shows a local download of the Windows release candidate. The source ZIP above runs the same workflow without an installer.

## Walkthrough

### 1. Import Résumés

Choose **Import / Export** and upload all three text files from `examples`. Leave Gemini off and select **Analyze and add candidates**. In an empty workspace, the summary should show three candidates added.

![Three sample documents ready to import using local parsing](docs/screenshots/import.png)

### 2. Search and Check the Match

Open **People Database**, enter `Docker`, then select **Apply search**. Open **Jordan Vale** under **Candidate detail** and compare the skills against the [original résumé](examples/Jordan%20Vale.txt).

| Candidate | Listed Skills | Search Result |
| --- | --- | --- |
| Avery Morgan | Python, Tableau | No Docker match |
| Casey Harper | Rust, Docker | Matches Docker |
| **Jordan Vale** | **Python, SQL, Docker** | **Matches both skills** |

### 3. Export to Excel

Open **Import / Export → Export**. Select **Generate Seven-section XLSX**, then **Download Seven-section XLSX**. This export contains the entire workspace, including Avery Morgan. For just the visible rows, use **Prepare visible CSV** in the People Database.

![Export controls for the CSV and Excel workbooks](docs/screenshots/export.png)

## Project Layout

| Folder | Contents |
| --- | --- |
| [desktop](desktop) | Streamlit application, database access and Windows packaging |
| [desktop/imports](desktop/imports) | Document parsing and spreadsheet mapping |
| [desktop/pages](desktop/pages) | Dashboard, search, review and export screens |
| [desktop/tests](desktop/tests) | Focused regression tests for this desktop snapshot |
| [demo](demo) | Isolated demo launcher and [video chapters](demo/chapters.md) |
| [examples](examples) | Three fictional candidates for a repeatable walkthrough |

### Run the Tests

From the repository root, after installing the dependencies above, run the following in PowerShell.

```powershell
Set-Location desktop
..\.venv\Scripts\python.exe -m pytest -q tests
```

### Data Handling and Limitations

- Use fictional documents for demonstrations. People with access to the local workspace can view its records.
- Review extracted names, roles and skills against the source. Scanned PDFs may require OCR before import.
- Gemini is optional. Enabling it for a document batch can send document content to the provider.
- This is the desktop app only. No hosted service or real candidate data is included.

## Older Windows Installer

The newest ready-made installer is **RC4**. It is older than this source code, so it does not have the December 2026 fixes and some screens look different. Use the steps above for the newest version.

1. Open the [RC4 release](https://github.com/Chris-Torres-dev/SME-Finder/releases/tag/v0.1.0-rc4) and download `SME-Finder-Setup-0.1.0-rc4.exe` (about 105 MB).
2. [Check the file](docs/archive/rc4/VERIFY-DOWNLOAD.md) before you run it. The installer is not signed, so Windows may show a warning.
3. Run the installer, then open **SME Finder** from the Start Menu. It opens in your browser and runs on your computer.
4. To close it, choose **Quit SME Finder** in the app. Closing the browser tab may leave it running.

RC4 is a test version. Try it with sample résumés first. See the [release notes](docs/archive/rc4/RELEASE-NOTES.md) for known limits.

## License

The source is here to read and try. No open-source license is granted.

## Contact

**Christopher Torres** · [LinkedIn](https://www.linkedin.com/in/christopher-torres-96bb2a318/) · [christopher.torres2132@gmail.com](mailto:christopher.torres2132@gmail.com)

Please keep résumés, passwords and API keys out of public issues. [Support](.github/SUPPORT.md) · [Report a Security Concern](.github/SECURITY.md)
