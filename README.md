# DocVision

DocVision is a Frappe app for ERPNext that turns paper into records. It reads business cards and supplier invoices with an AI model and creates the ERPNext record for you: a Contact, Lead, Customer or Supplier from a card, and a Purchase Receipt from a supplier invoice sent on Telegram. A person checks the result, and anything the app is not sure about is left for that person to decide.

Built and maintained by [FinByz Tech](https://finbyz.tech/erpnext), an ERPNext partner founded in 2016.

## Who it is for

- Sales teams who come back from meetings and trade shows with a stack of business cards.
- Stores teams who receive supplier invoices with every delivery and key each line into a Purchase Receipt by hand.

## What the app adds

### 1. Scan Card in the desk

- A **Scan Card** item in the menu of the Contact, Lead, Customer and Supplier lists.
- Upload a photo of a card, or take one with the device camera. The app reads the name, designation, company, email, phone numbers, website and address.
- A new, unsaved form opens with those fields filled in. You review, correct anything and save.
- Works with any OpenAI-compatible API (API key, base URL and model in **DocVision Settings**), or with an AI Agent from the FinByz AI app.

### 2. Business card bot on Telegram

- Sales users send a card photo to your Telegram bot from their phone.
- The bot looks for an existing Contact by email or company domain, then for a matching Customer, then for a Lead. If it finds one, it replies with the record. If not, it creates a new Lead and Contact and sends back the details.
- Only Telegram users you allow in **Telegram Setting** can use the bot.

### 3. Invoice Bot: supplier invoice to Purchase Receipt

- Stores users send a photo or PDF of a supplier invoice to a second Telegram bot. JPG, PNG, WEBP and multi-page PDF files are accepted.
- The app reads the supplier, invoice number and date, PO number and every line (description, supplier item code, HSN, quantity, UOM, rate and amount).
- It matches the supplier, finds the open Purchase Order (from the PO number, or from the supplier's open POs when the number is missing) and matches each line to a PO line or to the Item master.
- Matching is careful by design: sizes, pressure classes, material grades and end connections must agree, so a 3 inch item is not matched to a 4 inch one. When unsure, a line is left unmatched and shown to the user rather than guessed.
- It creates a Purchase Receipt with the invoice attached, and replies on Telegram with the receipt number, a link and any lines that need a look.
- Users can add instructions in the photo caption (skip a row, change a quantity, use another PO). If the bot needs an answer, it asks a question in the chat and waits.
- A supplier invoice already booked is flagged as a duplicate, not booked twice.
- Every invoice is logged as an **Invoice Bot Request** with its status (Queued, Processing, Waiting for Answer, Completed, Needs Review, Failed, Duplicate), what was read and how each line was matched.
- You choose whether receipts stay as drafts or are submitted. Any receipt with a warning stays a draft for the store to check.
- A scheduled job every 10 minutes marks requests that got stuck as failed, so nothing waits silently.

### DocTypes

| DocType | Purpose |
| --- | --- |
| DocVision Settings | API key, base URL and default model for Scan Card |
| Telegram Setting | Card bot token, AI Agent and allowed Telegram users |
| Invoice Bot Settings | Invoice Bot token, webhook, AI Agent, company, branch, warehouse, run-as user, match scores, auto-submit |
| Invoice Bot User | Telegram users allowed to send invoices, linked to an ERP user and store branch |
| Invoice Bot Request | One row per invoice received, with what was read, how it was matched and the Purchase Receipt made |

## Installation

DocVision needs ERPNext and the [FinByz AI](https://github.com/finbyz/FinByzAI) app.

```bash
bench get-app https://github.com/finbyz/FinByzAI.git --branch version-16
bench get-app https://github.com/finbyz/DocVision.git --branch version-16
bench --site your-site install-app finbyzai
bench --site your-site install-app docvision
```

## Set-up and first use

1. **Card scanning:** open **DocVision Settings** and enter your API key, base URL and model. Open the Contact list, choose **Scan Card** from the menu and upload a card.
2. **Card bot:** create a bot with Telegram's BotFather. In **Telegram Setting**, enter the bot token, pick the AI Agent and add the Telegram IDs of the users who may use it.
3. **Invoice Bot:** open **Invoice Bot Settings**. Enter the bot token, then use **Create AI Agent** and **Register Webhook**. Set the company, branch, accepted warehouse and the user the receipts are made as, the match scores, and whether to submit receipts. Allow each stores user in **Invoice Bot User** and link them to their ERP user.
4. Send `/start` to the bot, then send one invoice. Use `/status` to see your last invoice.

For the best reading, send invoice photos as a file so Telegram does not compress them, one invoice at a time, flat and in good light.

## Supported versions

| Branch | Frappe / ERPNext | Features |
| --- | --- | --- |
| version-16 | 16 (FinByz AI needs Frappe 16.60 or later) | Scan Card, card bot, Invoice Bot |
| version-15 | 15 | Scan Card |
| version-14 | 14 | Scan Card, card bot |

## Documentation and support

- Source code and issues: [DocVision on GitHub](https://github.com/finbyz/DocVision)
- More open-source apps: [ERPNext apps by FinByz](https://finbyz.tech/erpnext/apps)
- Need help with set-up or changes? [Contact FinByz Tech](https://finbyz.tech/contact)
- Privacy policy: [finbyz.tech/privacy-policy](https://finbyz.tech/privacy-policy)

## Licence

GNU General Public License v3.0. See [license.txt](license.txt).
