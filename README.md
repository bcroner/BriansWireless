# BriansWireless

Open-source software to run a wireless carrier: customers, SIM cards, phone numbers, prepaid plans, real-time metering, billing, and moving numbers in and out. License: AGPLv3.

It needs Python 3.11 or newer and nothing else.

```bash
python3 -m brianswireless demo     # one customer's first months, on a throwaway database
python3 -m unittest                # the tests
```

## How service works

- **Prepaid.** Each month is paid at its start. A customer can never owe money.
- **No overage charges.** When the data allowance is used up, the line slows down. The Device plan stops instead.
- **911 always goes through** the software's checks: suspended line, blocked phone, no SIM, no money, even a broken database.
- **Unpaid lines** keep working for 3 days, are then suspended, and end after 30 more days.
- **Calls abroad** are charged per started minute from the balance. Money is set aside before each stretch of the call. Destinations without a rate are blocked, as are premium and Caribbean +1 numbers often used for fraud.
- **Account protection.** Customers can lock their account against SIM swaps and transfers. Each request sends a notice. Wrong PINs lock out, and a staff PIN reset holds swaps and transfers for a day.

Plans, taxes, rates and time limits are in [`brianswireless/config.json`](brianswireless/config.json). **The prices are placeholders, not a costed business plan, and all taxes are zero until you set them.** To use your own copy, set `BW_CONFIG` to its path.

## Set it up

```bash
python3 -m brianswireless init
python3 -m brianswireless add-numbers +12025550100 +12025550101
python3 -m brianswireless make-sims 2 sims.csv
python3 -m brianswireless add-account "Ann Lee" ann@example.com CA      # asks for a PIN
python3 -m brianswireless pay 1 3000 receipt-1                          # cents, then a unique reference
python3 -m brianswireless activate 1 <iccid from sims.csv> basic
python3 -m brianswireless status 1
```

Run `daily` at least once a day (renewals, suspensions, number recycling) and `send-notices` every minute (needs `BW_SMTP_HOST`, `BW_SMTP_USER`, `BW_SMTP_PASSWORD`, `BW_MAIL_FROM`). `check` confirms the books balance. `--help` lists every command.

`init` writes a master key next to the database. Back it up separately. Without it the SIM keys and PINs cannot be used. With both files, a thief can clone SIMs.

## Web API

```bash
export BW_STAFF_TOKEN=$(openssl rand -hex 32) BW_NETWORK_TOKEN=$(openssl rand -hex 32)
python3 -m brianswireless serve --port 8080
```

Send `Authorization: Bearer <token>`. It listens on this computer only and has no encryption of its own, so put an HTTPS proxy in front before opening it to a network. All addresses are listed at the top of [`api.py`](brianswireless/api.py). The network ones:

| Address | Purpose |
|---|---|
| `POST /network/auth` | 4G and 5G SIM authentication vector, and resynchronisation |
| `POST /network/sessions` | Start data or a call. The reply says how much may be used, and at what speed |
| `POST /network/reports` | Report use and get the next grant. Resending is harmless |
| `POST /network/texts` | Authorise a text |

Incoming calls and texts are free and are not metered.

## Connecting a radio network

`export-open5gs` writes a script that loads active lines into [Open5GS](https://open5gs.org), an open-source 4G/5G core. Run it with `mongosh`, then delete it, because it contains SIM keys. Run it again after `daily` and after any block, swap or cancellation, since a stopped line stays on the network until you do.

- With Open5GS, let Open5GS authenticate the SIMs. `/network/auth` is for a core that asks an outside system. Using both for the same SIM makes the counters disagree.
- Open5GS does not call `/network/sessions`. It speaks Diameter (Gy) for live charging, and **that bridge is not written yet**. Until it is, data use is not metered on an Open5GS network.
- `config.json` uses the test network code 001-01. Use your own when you have one.

## What has and has not been checked

- SIM cryptography matches the 3GPP and FIPS test vectors, and Open5GS's own C code for the 4G and 5G keys.
- A simulated SIM joins, resynchronises, and rejects forged or replayed challenges.
- Random sequences of payments, calls, plan changes and renewals never unbalance the books or overdraw an account.
- **Not tested:** real SIM cards, radios, a running Open5GS, or a real phone company. SQLite suits a small carrier; no load test has been done.

## Before selling service in the US

The software does not make you a licensed carrier. Get a telecom lawyer. At least:

- **A network:** a wholesale deal with a carrier that owns towers (an MVNO), or your own spectrum and radios.
- **FCC registration** (Form 499-A), universal service payments, yearly customer-privacy (CPNI) certification, CALEA wiretap support, and state registrations and taxes.
- **Robocall Mitigation Database filing.** The FCC [reminded MVNOs in February 2026](https://docs.fcc.gov/public/attachments/DA-26-174A1.pdf) that this includes them.
- **SIM-swap and port-out rules** (47 CFR 64.2010(h) and 52.37). [Compliance has been required since December 17, 2026](https://natlawreview.com/article/fcc-sim-swap-and-port-out-fraud-compliance-deadline-set-dec-17). The locks, notices and PIN checks here are meant to help. They have not had a legal review, and staff training and fraud handling are up to you.
- **911 delivery and location**, which happen in the network, not in this software.
- **Number aging.** Returned numbers rest 60 days here. [The rule is 45 to 90](https://nanpa.com/sites/default/files/2024-07/NANPA_45_Day_Min%20Aging_Reminder.pdf) for residential numbers.
