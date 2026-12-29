# SME Finder

**Find people by skill, check their experience, and export a roster to Excel.**

SME Finder is a Windows app that opens in your browser. You can import résumés and search them locally without an online account or an AI key.

**Desktop preview** · 0.1.0-rc6 &nbsp; · &nbsp; **Development paused** · No updates are currently scheduled.

## Finding a Python Developer Who Uses Docker

Three fictional résumés went into this workspace. Searching for **Docker** returned two people. Only Jordan Vale also listed **Python**.

![A Docker search in SME Finder returns Casey Harper and Jordan Vale](docs/screenshots/search.png)

| Candidate | Skills Listed | Match |
| --- | --- | --- |
| **Jordan Vale** | Python, SQL, Docker | Both skills |
| Casey Harper | Rust, Docker | Docker only |
| Avery Morgan | Python, Tableau | Python only |

## Desktop Walkthrough

### 1. Import Résumés

Create a local workspace, then open **Import / Export**. Select the documents together and choose **Analyze and add candidates**. The import summary shows which records were added, merged, or flagged for review.

![Three sample résumés selected for local processing with Gemini off](docs/screenshots/import.png)

### 2. Review the Shortlist

In **People Database**, enter a skill and select **Apply search**. Open **Candidate detail** to compare experience, education, and skills with the original résumé. Scanned PDFs may need text recognition before import.

### 3. Export the Results

Use **Prepare visible CSV** for the rows on the current page. To compare everyone, open **Import / Export → Export** and choose **Generate Seven-section XLSX**, then **Download Seven-section XLSX**. The workbook includes all three profiles, even with a search filter active.

![CSV and Excel options for exporting the entire workspace](docs/screenshots/export.png)

## Download for Windows

The newest version you can download is **RC4**. The screenshots above show RC6, which is not published yet, so some screens will look different.

1. Open the [RC4 release](https://github.com/Chris-Torres-dev/SME-Finder/releases/tag/v0.1.0-rc4) and download `SME-Finder-Setup-0.1.0-rc4.exe` (about 105 MB).
2. [Check the file](docs/archive/rc4/VERIFY-DOWNLOAD.md) before you run it. The installer is not signed, so Windows may show a warning.
3. Run the installer, then open **SME Finder** from the Start Menu. It opens in your browser and runs on your computer.
4. To close it, choose **Quit SME Finder** in the app. Closing the browser tab may leave it running.

RC4 is a test version. Try it with sample résumés first. See the [release notes](docs/archive/rc4/RELEASE-NOTES.md) for known limits.

The application source is private.

## Contact

**Christopher Torres** · [LinkedIn](https://www.linkedin.com/in/christopher-torres-96bb2a318/) · [christopher.torres2132@gmail.com](mailto:christopher.torres2132@gmail.com)

Please keep résumés, passwords, and API keys out of public issues. [Support](.github/SUPPORT.md) · [Report a Security Concern](.github/SECURITY.md)
