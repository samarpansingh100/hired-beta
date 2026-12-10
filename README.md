# H!red

H!red helps students review resumes and explore job listings. It extracts resume text, summarizes relevant skills and experience, and points out where a project or experience statement could describe its outcome, measurement, or method more clearly. It also suggests role directions and links to original job postings.

## Run locally

Use Python 3.13. Open PowerShell and run:

```powershell
git clone https://github.com/samarpansingh100/hired-beta.git
Set-Location hired-beta
py -3.13 -m venv .venv-beta
.\.venv-beta\Scripts\python.exe -m pip install -r requirements.txt
.\.venv-beta\Scripts\python.exe -m hired.app
```

Open a second PowerShell window in the same checkout and run:

```powershell
.\.venv-beta\Scripts\python.exe -m hired.worker
```

Open [H!red on this device](http://127.0.0.1:8765/). Keep both processes running while using the app. On macOS or Linux, use python3.13 to create the environment and .venv-beta/bin/python to run the equivalent commands.

## What you can do

- Create a local account with an email address and a separate H!red password. The email is a login identifier. Use a password of at least 12 characters.
- Upload a text-based PDF or DOCX up to 15 MB. The worker processes it in the background. The status page and Saved analyses show progress. Image files and scanned PDFs require optional OCR dependencies and model files.
- Open saved reports and download or delete analyses and their associated resumes.
- Browse the Currently hiring directory by role, company, or city, with filters for work area, date, experience, employment type, and workplace. Listing coverage and filter accuracy depend on what the job feeds provide.

Role suggestions and resume feedback describe evidence in the document. They cannot verify resume claims or predict interviews or hiring. Check each posting and apply through its original source.

## Accounts and privacy

The default setup uses SQLite and binds to localhost. Your classmates can run separate copies on their own devices. The repository is the downloadable source for the beta.

Passwords are stored as salted scrypt-based verifiers. Saved resumes, reports, queued uploads, and session payloads are encrypted. The app checks account ownership when serving private records and downloads. The job feed integrations do not receive resume text. Local accounts do not verify mailbox ownership or offer password recovery.

## How it works

- **Web app:** Starlette and Uvicorn serve the interface, account actions, and job directory.
- **Storage:** SQLite is the local default. The code also supports PostgreSQL and includes a migration utility for rehearsed cutovers.
- **Analysis:** A separate Python worker claims durable jobs, extracts resume text, and saves a report. Bounded attempts and expiring claims let interrupted work recover.
- **Matching:** The baseline uses rules and keywords. Optional OCR and neural ranking require additional dependencies and model files.

See the [issue tracker](https://github.com/samarpansingh100/hired-beta/issues) for feedback. Include steps to reproduce a bug and use sample data. Keep resumes, account credentials, and private reports out of public issues.

Built by [Samarpan Singh](https://github.com/samarpansingh100).
