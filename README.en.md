# InvoiceFlowAI / Invoice Assistant / Invoice Downloader — Email E-Invoice OCR to Excel

<div align="center">

**English** | [中文](README.md)

</div>




<div align="center">

![Python](https://img.shields.io/badge/Python-3.10+-blue?logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-Apache--2.0-blue)
![AI](https://img.shields.io/badge/AI-GLM--4.5V%20%7C%20GLM--OCR-purple)
![Platform](https://img.shields.io/badge/Platform-Windows%2011-lightblue?logo=windows)
![Status](https://img.shields.io/badge/Status-Stable-brightgreen)

**A Windows invoice assistant for personal work reimbursement: connect QQ Mail / 163 Mail → download PDF/OFD/XML e-invoices and Baiwang invoice links → AI OCR recognition → local archive → Excel reimbursement summary**

Chinese search intent: **发票助手**, **发票管家**, **报销助手**, **电子发票归档**, **发票报销**, **QQ邮箱发票自动下载**, **163邮箱电子发票归档**, **OFD发票下载**, **百望云发票下载**, **Windows发票管理**.

Download: [latest Windows portable release](https://github.com/EthanYoQ/Invoice-Downloader/releases/latest)

*Email and invoice files are processed locally. If you enable GLM OCR / vision recognition, invoice images are sent to your configured model provider for extraction.*

</div>

<p align="center">
  <img src="./docs/images/invoiceflowai-hero-en.png" alt="InvoiceFlowAI Windows invoice assistant with real setup, processing, and safety screens" />
</p>

---

## v2026.07.13.1 · Reliability and Background Experience Update

This release rebuilds the critical path around one requirement: every expected invoice must be captured, archived correctly, and paired with its supporting document. It was accepted through a full Windows frontend batch run against a finalized truth set.

### Measured improvements

| Acceptance item | Result in this release |
|-----------------|------------------------|
| Truth-set scope | QQ `INBOX`, local mail dates from `2025-11-25` through `2026-06-14`, covering `215` expected documents |
| P0 · Missing document | `0`; `215 / 215` uniquely matched |
| P1 · Classification, field, or archive error | `0` |
| P2 · Invoice/supporting-document pairing error | `0` |
| Pairing validation | `10 / 10` hotel invoice/folio pairs and `16 / 16` ride invoice/itinerary pairs |
| Windows background windows | Real Playwright Node and Chromium launches verified with `0` visible console windows |
| Automated regression | `818` pytest cases and `109` subtests passed |

> These figures describe the acceptance baseline for the specified mailbox, date window, and finalized truth set. They are not an unconditional accuracy claim for arbitrary mailbox contents.

### How it works

- **Killable URL-recovery worker pool**: Playwright recovery now runs in workers with bounded concurrency, hard timeouts, and process-tree cleanup, so one stalled page cannot block the full batch.
- **Direct recovery before browser fallback**: provider download paths and local field validation run first; browser recovery is used only when required, and every path records an explicit terminal outcome.
- **Evidence binding and fail-closed handling**: archived files remain bound to source email, provider identity, and final-file evidence. Partial writes, collisions, abnormal exits, and incomplete results are never reported as success.
- **Deterministic pairing and adjacent naming**: hotel invoices/folios and ride invoices/itineraries are paired by business keys and receive adjacent names with the same date, sequence, and amount.
- **Three-layer no-window launch on Windows**: the URL worker, Playwright Node driver, and Chromium child process each use a Windows hidden-launch strategy, preventing repeated black console windows during recovery.

Full release and portable package: [v2026.07.13.1 Release](https://github.com/EthanYoQ/Invoice-Downloader/releases/tag/v2026.07.13.1)

---

## 🎬 Video Introduction

https://github.com/user-attachments/assets/ae945367-35d3-4412-9fa0-c3bde80e2de5

## 🖥️ Interface Preview

### Setup: Mailbox, Recognition, Date Range, and Local Output

![InvoiceFlowAI setup screen with sanitized example mailbox, masked credentials, date range, and local archive configuration](docs/images/invoiceflowai-setup-zh.png)

### Processing Center: Progress, Counters, and Live Logs

![InvoiceFlowAI processing center showing progress, scanned email count, recognized invoice count, exceptions, and execution logs](docs/images/invoiceflowai-processing-zh.png)

### Safety Notice: Review Before Using Results

![InvoiceFlowAI disclaimer explaining mailbox authorization, API usage, data security, and manual review requirements](docs/images/invoiceflowai-disclaimer-zh.png)

---

## ✨ Key Highlights

| &nbsp; | Feature | Description |
|--------|---------|-------------|
| 🔒 | **One-click launch, ready to use** | Extract and run — no need to install Python or any dependencies |
| 🤖 | **Dual-engine AI recognition** | Track A (OCR precision flow) + Track B (vision fallback flow), automatic switching with no manual operation needed |
| 🔍 | **Four-layer smart funnel** | Whitelist domains → Subject keywords → Body detection → QR code scanning, precisely filtering non-invoice emails |
| 📄 | **Link-based invoice auto-recovery** | Playwright automatically opens Baiwang Cloud and tax platform links, downloading official PDF archives |
| 🧾 | **Automatic invoice/document pairing** | Hotel invoice/folio and ride invoice/itinerary pairs are archived with adjacent names |
| 🪟 | **Quiet background processing** | URL workers, Node, and Chromium run without repeatedly opening console windows |
| 🗂️ | **Natural language classification rules** | Supports custom rules like "Didi rides over 100 yuan go into the high-amount category" |
| 📊 | **One-click Excel report** | Automatically generates `summary_report.xlsx`, covering invoice lists and amount summaries |

---

## 🏗️ Overall Workflow

```mermaid
flowchart LR
    A["📧 QQ / 163\nMailbox IMAP"] --> B["📥 Email Fetching\nEmailFetcher"]
    B --> C{"🔍 Four-layer\nSmart Funnel"}
    C -->|"Pass"| D["📎 Attachment Extraction\nZIP Recursive Unpack"]
    C -->|"Discard"| X["🗑️ Non-invoice Emails"]
    D --> E{"Attachment Type?"}
    E -->|"PDF/OFD/XML"| F["🤖 AI Extraction Engine"]
    E -->|"URL Link"| G["🌐 PDF Recovery\nPlaywright"]
    G --> F
    F --> H{"Extraction\nSuccessful?"}
    H -->|"✅"| I["📂 Smart Classification\nRule-based Renaming"]
    H -->|"❌"| J["📁 Manual_Check"]
    I --> K["🗂️ Local Archiving"]
    K --> L["📊 Excel Report"]
```

---

## 🤖 Dual-Engine AI Extraction Architecture

The system employs **Track A + Track B + Local Fallback** as a three-layer defense. If any layer succeeds, its result is adopted, ensuring an extremely high recognition success rate.

![Dual-Engine AI Recognition Architecture](docs/track-ab.svg)

> **Why this design?**
> - **Track A** (OCR + LLM): Highest precision — extracts text structure first, then understands it
> - **Track B** (glm-4.5V Vision): Directly "looks at the image" — ideal for complex layouts or image-based invoices
> - **Local Fallback**: Local regex rules — works offline with zero API consumption

---

## 🔍 Four-Layer Smart Filtering Funnel

The system does not call AI for every email. Instead, it first passes through a four-layer funnel for precise filtering, significantly reducing false recognition rates and API costs.

![Four-Layer Smart Filtering Funnel](docs/funnel.svg)

After passing the filter, attachments also go through a **three-tier decision process**:

| Tier | Trigger Condition | Handling |
|------|-------------------|----------|
| 🗑️ **Tier A** (Discard) | Tracking pixels, logos, decorative images (≤32px) | Skipped directly |
| 📦 **Tier B** (Hold) | Attachments >5MB, ZIP unpack failure | Retained but not processed |
| ✅ **Tier C** (Archive) | Normal PDF/OFD/XML | Enters AI extraction pipeline |

---

## 🌐 Three-Tier PDF Recovery Strategy

Many invoice emails only contain "click to download" links. The system automatically identifies the platform and selects the optimal approach:

```mermaid
flowchart TD
    Link(["🔗 Invoice Links in Email"]) --> Detect{"Identify Link Platform"}
    Detect -->|"Baiwang Cloud"| BW["🏢 Playwright Automation\nLogin → Click Download → Capture File\nField Matching Verification"]
    Detect -->|"Tax Bureau · Nuonuo · Aisino"| DI["📥 Direct HTTP Download\nIdentify Invoice Family\nLocal Field Validation"]
    Detect -->|"Unknown Webpage"| Generic["🌐 Web to PDF\nDetect Login/Captcha\nA4 Format Rendering"]
    BW & DI & Generic --> Final(["📄 Local PDF"])
    Final --> AI(["🤖 AI Extraction Pipeline"])
```

---

## ⚙️ Configuration Guide

> Only needs to be configured once on first use; after that, just click run for each scan.

### Step 1 · Enable 163 Mailbox IMAP

<details>
<summary>📖 Click to expand detailed steps for 163 mailbox</summary>

**Server Parameters**

| Parameter | Value |
|-----------|-------|
| IMAP Server | `imap.163.com` |
| Port | `993` (SSL/TLS) |

**Setup Steps**

1. Log in to [mail.163.com](https://mail.163.com), click **Settings** in the upper right corner
2. Select **POP3/SMTP/IMAP** from the dropdown menu
3. Find **IMAP/SMTP Service**, click the **Enable** button on the right
4. An "Account Security Verification" window will appear:
   - **QR Code Method** (Recommended): Scan the QR code with your phone to automatically send a verification SMS
   - **Manual Method**: Manually send an SMS to the designated number as prompted
5. After sending the SMS, click **I Have Sent It**
6. The system generates a **16-character authorization code** (letter combination, **only displayed once — copy and save it immediately**)

> ⚠️ The authorization code is not your mailbox login password. It is a separate password specifically for third-party clients, and it is case-sensitive.

📚 [163 Mailbox Official Help](https://help.mail.163.com/)

</details>

---

### Step 2 · Enable QQ Mailbox IMAP

<details>
<summary>📖 Click to expand detailed steps for QQ mailbox</summary>

**Server Parameters**

| Parameter | Value |
|-----------|-------|
| IMAP Server | `imap.qq.com` |
| Port | `993` (SSL/TLS) |

**Setup Steps**

1. Log in to [mail.qq.com](https://mail.qq.com), click the **Settings** icon in the upper right corner
2. Select the **Account** tab
3. Find **POP3/IMAP/SMTP/Exchange/CardDAV/CalDAV Service**
4. Click **Manage Service** → **Enable Service**
5. Click **Generate Authorization Code** and complete identity verification:
   - **QR Code Method** (Recommended): Scan the QR code with your phone to automatically send a verification SMS
   - **Manual Method**: Send "Configure Email Client" to **1069070069** using your QQ-linked phone
6. Click **I Have Sent It** — the authorization code is generated instantly after verification (**save it immediately**)

> ⚠️ The authorization code automatically becomes invalid after changing your QQ password and must be regenerated.

📚 [QQ Mailbox Official Help](https://service.mail.qq.com/detail/0/339)

</details>

---

### Step 3 · Obtain Zhipu GLM API Key

<details>
<summary>📖 Click to expand GLM API configuration steps</summary>

The system uses **GLM-4.5V** (multimodal vision) and **GLM-OCR** to recognize invoice content.

**Steps**

1. Visit [open.bigmodel.cn](https://open.bigmodel.cn/) and register an account
2. Go to Console → **API Keys** → **Create API Key**
3. Copy and save the Key (format: `xxxxxxxx.xxxxxxxxxxxxxxxx`)

**Cost Reference**

| Scenario | Description |
|----------|-------------|
| 🎁 New User Bonus | 5 million GLM-4 tokens gifted (valid for 30 days) |
| 💰 Recommended Top-up | **Under 5 yuan**, pay-as-you-go |
| 📊 Usage Estimate | Each invoice consumes approximately 1,000–3,000 tokens; for 200 invoices/month, 5 yuan lasts about 12 months |

📚 [Zhipu AI Open Platform](https://open.bigmodel.cn/)

</details>

---

## 🚀 Quick Start

```
Step 1  Extract the software package to a regular folder (avoid cloud sync directories)
        Keep the _internal folder in the same directory as InvoiceFlowAI.exe
        ↓
Step 2  Double-click to run InvoiceFlowAI.exe
        The settings interface automatically appears on first launch
        ↓
Step 3  Fill in the configuration and save:
        · Email address + authorization code (QQ or 163)
        · GLM API Key
        ↓
        Click "Start Scanning" → Wait for completion
        Invoices are automatically archived to the "Invoice Organizer" folder on your desktop ✅
```

---

## 📁 Output Directory Structure

```
Invoice Organizer/
├── Train Tickets/
│   └── 20260315-Beijing-Shanghai-Train-Ticket.pdf
├── Flight Tickets/
│   └── 20260301_Flight_1280.00_Air-China.pdf
├── Hotel Invoices/
│   ├── 20260310-Hotel-01-Invoice_888.00.pdf
│   └── 20260310-Hotel-01-Folio_888.00.pdf
├── Taxi/
│   ├── 0312-DiDi-01-Invoice_45.50.pdf
│   └── 0312-DiDi-01-Itinerary_45.50.pdf
├── Dining/
├── Manual Review/     ← Materials that cannot be confirmed reliably
├── Non-target Company Invoices/
└── summary_report.xlsx
```

---

## ❓ FAQ

<details>
<summary>Q: White screen or no response after launching the software?</summary>

- Make sure the **entire archive is extracted**; the `_internal` folder must be in the same directory as `InvoiceFlowAI.exe`
- Avoid placing the software in a directory containing **Chinese characters or spaces**

</details>

<details>
<summary>Q: Very few invoices found after scanning?</summary>

- In the software's time range settings, **adjust the start date to more than 180 days ago**
- Some mailboxes default to fetching only the last 30 days of emails — select "Fetch all emails" in the mailbox IMAP settings

</details>

<details>
<summary>Q: Authentication failure after entering the authorization code?</summary>

- **QQ Mailbox**: Must be obtained through "Manage Service → Generate Authorization Code" — it is **not your QQ password**
- **163 Mailbox**: Must be generated from the "Enable IMAP Service" popup — it is **not your mailbox login password**, and it is case-sensitive
- The QQ authorization code must be regenerated after changing your QQ password

</details>

<details>
<summary>Q: GLM API reports insufficient balance?</summary>

Log in to [open.bigmodel.cn](https://open.bigmodel.cn/) → Billing Center → Top Up. Recommended top-up of **5 yuan**, pay-as-you-go.

</details>

<details>
<summary>Q: Some invoices end up in the Manual_Check folder?</summary>

This is normal. When AI recognition confidence is insufficient, the system automatically places invoices in the `Manual_Check` queue for manual confirmation. This is usually caused by blurry images, non-standard documents, or encrypted PDFs.

</details>

---

## 🛡️ Privacy & Security

- All emails and invoice files are processed **locally** and are never uploaded to any server
- Mailbox credentials are encrypted and stored via **Windows DPAPI**, decryptable only by the current Windows account
- The GLM API only receives **invoice images** (Base64) for text recognition and does not send the original email content

---

## ⚠️ Disclaimer

By using this software, you acknowledge and accept the following terms.

**Compliant Use** · This software accesses mailboxes through IMAP in **read-only** mode. It does not send, delete, or modify any emails. Users must ensure they have legitimate authorization for the mailboxes being processed.

**Purpose** · This software is intended only as an automation assistant for downloading, recognizing, classifying, and archiving invoice-related emails and files.

**Accuracy & Compliance** · The author does not warrant the accuracy, completeness, legality, tax compliance, financial compliance, or accounting compliance of any invoice data or generated results. Users must independently verify all invoices, reimbursements, tax filings, accounting records, and compliance outcomes before relying on them.

**Data** · When calling the GLM API, invoice images are sent to Zhipu AI servers for recognition, subject to the [Zhipu AI Privacy Policy](https://www.zhipuai.cn/zh/privacy). Original email content is never sent.

**Liability** · The author is not liable for any losses, omissions, errors, failed reimbursements, tax risks, compliance issues, or data loss arising from use of this software.

**Third-Party Services**

| Service | Purpose | Provider |
|---------|---------|----------|
| Zhipu GLM API | Invoice OCR and visual recognition | Beijing Zhipu Huazhang Technology Co., Ltd. |
| QQ Mailbox IMAP | Email reading | Tencent Technology (Shenzhen) Co., Ltd. |
| 163 Mailbox IMAP | Email reading | NetEase (Hangzhou) Network Co., Ltd. |

---

## 📜 License

Licensed under the [Apache License 2.0](LICENSE). Commercial use, modification, distribution, and closed-source integration are permitted, provided that redistributions retain the copyright notice, license notice, and author attribution in [NOTICE](NOTICE).

---

<div align="center">

Made with ❤️ by **EthanYoQ / Wei Zhang**

[Report Issues](https://github.com/EthanYoQ/Invoice-Downloader/issues) · [Zhipu AI Open Platform](https://open.bigmodel.cn/) · [163 Mailbox Help](https://help.mail.163.com/) · [QQ Mailbox Help](https://service.mail.qq.com/detail/0/339)

</div>
