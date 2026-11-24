# Wedding_invite

Personalized wedding invitations sent on WhatsApp. For each guest the app writes their
Gujarati name in red on page 1 of the chosen invite PDF, shows a preview of every page, sends
the PDF from a linked WhatsApp number, and marks the guest as "Sent" in the Excel sheet.

## How it works

| Part | Tech | What it does |
|---|---|---|
| `pdfgen.py` | PyMuPDF | Stamps the name on the dotted line (HarfBuzz shaping, so Gujarati conjuncts render correctly) |
| `sheet.py` | openpyxl | Reads guests (name + phone), normalizes Indian numbers, writes the Sent status |
| `server.py` | FastAPI | Serves the UI, preview images and PDFs, and talks to the WhatsApp service |
| `wa/server.mjs` | Node + Baileys | Linked-device WhatsApp connection per sender (QR link), sends PDFs with a 20–40 s safety gap |
| `ui/index.html` | Vanilla JS | Guest navigator, invite/font/alignment/size/position controls, live preview, send |

## Setup (Windows)

Requires Python 3.10+ and Node 20+.

```
pip install -r requirements.txt
cd wa && npm install
```

Edit `config.json`: the template PDF paths (`templates`, `sangeet`) and the guest sheet path (`sheet`).
The sheet needs `Name` and `Phone Number` columns; the app adds `Status`, `Sent At`, `Invite`, `Sent To` and `Sender`.

## Run

Double-click `start.bat`, or run it from a terminal. It starts both services and opens http://127.0.0.1:8000.

Link a number with **+ Link number**, then scan the QR code from WhatsApp → Linked devices → Link a device.

## Privacy

`wa/auth/` holds the WhatsApp login, and `out/` and `sent_log.csv` hold guest names and numbers.
These are git-ignored. Never commit or share them.
